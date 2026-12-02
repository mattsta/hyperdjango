"""Organization membership authority — the tables every other subsystem reads.

:class:`Membership` is the single answer to "which organizations does this user
belong to, in what state". Tenancy, RBAC, metering, rate limiting, API keys and
admin all consume it instead of re-deriving membership from their own tables.

An :class:`Organization` **is** a tenant: a ``TenantMixin`` model scopes to
``organization.id`` unchanged. Roles are deliberately NOT a column here — they
live in the RBAC group junction scoped to the organization, so RBAC stays the
one permission authority and ``Membership`` carries only existence, state and
which membership is the user's default.

All DDL comes from the Model definitions below via ``provision_tables()``.
No raw SQL at all — the Models are the single source of truth, including the
compound and partial indexes, which ``Meta.indexes`` carries as ``Index``
entries so ``hyper setup`` creates them like every other index.

Nothing outside the write authority creates a row here. A membership written
directly carries no role grant, no meter account, no seat check and no auth
epoch bump, so the four subsystems that consume it disagree with it from the
moment it exists; :class:`~hyperdjango.orgs.service.OrgService` is what makes
those writes one transaction, which is why the example below goes through it.

Usage:
    from hyperdjango.orgs.models import ensure_org_tables
    from hyperdjango.orgs.service import OrgService

    await ensure_org_tables()
    service = OrgService(db, policy, registry=plans)
    org = await service.create_org(founder, "acme", "Acme")
    await service.add_member(founder, org, teammate, roles=("member",))
"""

import math
from datetime import datetime, timedelta
from typing import Annotated

from hyperdjango.auth.user import Group, User
from hyperdjango.civil import utc_instant
from hyperdjango.clock import utc_now
from hyperdjango.constraints import Check
from hyperdjango.database import get_db
from hyperdjango.enums import Enum
from hyperdjango.expressions import Q
from hyperdjango.intervals import IntervalLedgerMixin
from hyperdjango.migrations import provision_tables
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    Index,
    Model,
    generate_ddl_for_model,
)
from hyperdjango.native import fast_json_dumps
from hyperdjango.timeline import StatusEvent, StatusTimelineMixin
from hyperdjango.types import JSONValue

# ── Declared constraints ─────────────────────────────────────────────────
# Each value an organization row holds is constrained HERE, on the field that
# stores it, and nowhere else. The write authority validates what it is about
# to write through these same field validators (``validate_org_field``), the
# request serializers take their bounds from these constants, and the database
# is handed values that already satisfy them — so a route, the CLI, the admin
# and an application calling the service directly all refuse the same input
# with the same words.

#: A slug is a DNS label: lowercase ASCII letters, digits and interior
#: hyphens, at most 63 characters. It is what URLs, headers and the tenant
#: claim carry, so anything a label cannot hold is refused rather than
#: rewritten into a different organization's name.
ORG_SLUG_MAX_LENGTH = 63
ORG_SLUG_PATTERN = r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z"

#: A display name: printable text. C0 and C1 controls (NUL among them, which
#: PostgreSQL cannot store in text at all), DEL, and the bidirectional
#: embedding / override / isolate / mark characters that make a name render as
#: something other than what it is.
ORG_NAME_MAX_LENGTH = 200
# Written as escapes the REGEX reads (``\\u202a`` is a backslash, a ``u`` and
# four hex digits in this string), never as the characters themselves: a
# source file holding the invisible bidi controls it is refusing is the
# attack it describes.
_NAME_REFUSED = (
    "\\x00-\\x1f\\x7f-\\x9f"  # C0 and C1 controls, DEL
    "\\u061c\\u200e\\u200f"  # bidi marks (ALM, LRM, RLM)
    "\\u202a-\\u202e"  # bidi embeddings and overrides
    "\\u2066-\\u2069"  # bidi isolates
)
ORG_NAME_PATTERN = "^[^" + _NAME_REFUSED + "]+\\Z"

#: An invitation address. The local part is kept exactly as written (RFC 5321
#: makes it case-sensitive); the domain is stored case-folded by the writer,
#: since a domain is not. Empty only on an invitation bound to an account
#: rather than to an address.
ORG_EMAIL_MAX_LENGTH = 254
ORG_EMAIL_PATTERN = r"^(?:[^@\s\x00-\x1f\x7f]+@[^@\s\x00-\x1f\x7f]+)?\Z"

#: Settings are the application's own keys, stored as one JSONB value that
#: travels with the organization. Bounded so one organization cannot make every
#: read of its row arbitrarily expensive.
ORG_SETTINGS_MAX_BYTES = 65536
ORG_SETTINGS_KEY_MAX_LENGTH = 128
ORG_SETTINGS_MAX_DEPTH = 32


def _settings_value_refusal(value: JSONValue, path: str, depth: int) -> str | None:
    """Why ``value`` cannot be stored in the settings column, or None.

    JSONB holds exactly JSON: no NaN or infinity (the bind refuses them, as a
    server error), no NUL inside a string (PostgreSQL refuses the escape), no
    key that is not a string. Checked here so the refusal names the setting.
    """
    if depth > ORG_SETTINGS_MAX_DEPTH:
        return f"{path} nests deeper than {ORG_SETTINGS_MAX_DEPTH} levels"
    if value is None or isinstance(value, bool | int):
        return None
    if isinstance(value, float):
        return None if math.isfinite(value) else f"{path} is not a finite number"
    if isinstance(value, str):
        return f"{path} contains a NUL character" if "\x00" in value else None
    if isinstance(value, list):
        for index, item in enumerate(value):
            refusal = _settings_value_refusal(item, f"{path}[{index}]", depth + 1)
            if refusal is not None:
                return refusal
        return None
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                return f"{path} has a key that is not a string"
            if "\x00" in key:
                return f"{path} has a key containing a NUL character"
            refusal = _settings_value_refusal(item, f"{path}.{key}", depth + 1)
            if refusal is not None:
                return refusal
        return None
    return f"{path} is a {type(value).__name__}, which JSON cannot hold"


def settings_key_refusal(key: str) -> str | None:
    """Why ``key`` cannot name a setting, or None.

    Shared with the request serializer, so a body is refused in the words the
    model uses.
    """
    if not isinstance(key, str) or not key:
        return "every settings key must be a non-empty string"
    if len(key) > ORG_SETTINGS_KEY_MAX_LENGTH:
        return (
            f"settings key {key[:32]!r}... is longer than "
            f"{ORG_SETTINGS_KEY_MAX_LENGTH} characters"
        )
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in key):
        return f"settings key {key!r} contains a control character"
    return None


def settings_value_refusal(key: str, value: JSONValue) -> str | None:
    """Why ``value`` cannot be stored under the settings key ``key``, or None."""
    return _settings_value_refusal(value, key, 1)


def org_settings(value: dict[str, JSONValue]) -> dict[str, JSONValue]:
    """The field validator for ``Organization.settings``.

    Every key a non-empty printable string of bounded length, every value
    representable in JSONB, the whole at most :data:`ORG_SETTINGS_MAX_BYTES`
    encoded. Raises ``ValueError`` naming the offending key.
    """
    if not isinstance(value, dict):
        raise ValueError("settings must be an object")
    for key, item in value.items():
        refusal = settings_key_refusal(key)
        if refusal is None:
            refusal = _settings_value_refusal(item, key, 1)
        if refusal is not None:
            raise ValueError(refusal)
    encoded = len(fast_json_dumps(value))
    if encoded > ORG_SETTINGS_MAX_BYTES:
        raise ValueError(
            f"settings encode to {encoded} bytes; at most "
            f"{ORG_SETTINGS_MAX_BYTES} are stored per organization"
        )
    return value


class MembershipState(Enum):
    """Lifecycle state of one user's membership in one organization."""

    ACTIVE = "active"
    """The member may act inside the organization."""

    SUSPENDED = "suspended"
    """Retained for history and re-activation; grants nothing."""


class SubscriptionState(Enum):
    """The state one subscription period holds its plan in.

    The two entitling states are :attr:`ACTIVE` and :attr:`TRIALING`: while a
    period in either holds, the organization acts under the plan it names.
    In :attr:`PAST_DUE`, or when no period holds at all, it falls back to the
    registry's default plan, so losing a subscription degrades to the free tier
    rather than to an error.

    There is no "canceled" state: a canceled subscription is one whose period
    was closed (``cancel_subscription``), and "no period holds now" is what
    that means — recorded as the closed period's ``ended_at``, ``ended_by``
    and ``reason``.
    """

    ACTIVE = "active"
    """Paid and current; the plan applies until the period's ``valid_until``
    (open when the billing adapter binds no end)."""

    TRIALING = "trialing"
    """Inside a trial; the plan applies until the period's ``valid_until``,
    which a trial must have — at that instant no period holds, and the
    organization is on the default plan with no job having run."""

    PAST_DUE = "past_due"
    """Payment failed and dunning is under way. The plan no longer applies;
    recovering the payment is a new ``ACTIVE`` period."""


#: The status-timeline entity names and categories the organization layer
#: records its lifecycle under. An organization is IN SERVICE when no event of
#: either organization category holds: ``lifecycle`` is the owner's
#: (``deactivated``, ``pending_deletion``), ``suspension`` the operator's
#: (``suspended``) — two categories, so lifting one never lifts the other: an
#: owner reactivating their organization does not end the operator's
#: suspension of it, and the operator lifting a suspension does not undo the
#: owner's deactivation.
ORG_ENTITY = "organization"
#: The longest reason a lifecycle change records: a sentence for the history,
#: not a document.
ORG_REASON_MAX_LENGTH = 500
MEMBERSHIP_ENTITY = "membership"
LIFECYCLE = "lifecycle"
SUSPENSION = "suspension"
DEACTIVATED = "deactivated"
PENDING_DELETION = "pending_deletion"
SUSPENDED = "suspended"


class Organization(StatusTimelineMixin, TimestampMixin, Model):
    """An organization: the tenant every organization-scoped row belongs to.

    ``owner_user_id`` is cleared on user deletion: an organization outlives any
    individual account.

    ``is_personal`` marks the one organization the platform created for a
    user when they signed up (``policy.personal_org``). It is set by the
    service only, never by a request, and it is a contract: a personal
    organization has exactly one member — its owner — so adding a member,
    inviting anyone and transferring it are refused, and a user has at most
    one (the partial unique index below).

    Organizations are flat. Structure inside one is teams; a tree of
    organizations would need an answer to what a parent's owner may do in a
    child and what a child's member sees of the parent, and no consumer asks
    for one — an unread ``parent_id`` column only advertised a tree nothing
    built.

    Whether it is in service is not a column. It is the organization's status
    timeline (``TimelineConfig`` below): each deactivation, suspension and
    scheduled deletion is an event with its start, its end, who did it and
    why, and the organization is in service exactly when none holds
    (:func:`hyperdjango.orgs.lifecycle.out_of_service`). Every change to it is
    a write of the service that raises the policy generation in the same
    transaction, so a session carries the fact materialized — no request reads
    the timeline.
    """

    class Meta:
        table = "hyper_organizations"
        # Written only by OrgService.
        write_authority = "hyperdjango.orgs.service.OrgService"
        indexes = [
            # A user has at most one personal organization. Held by the
            # database, so two concurrent creations cannot both succeed.
            Index(
                fields=("owner_user_id",),
                unique=True,
                where="is_personal",
                name="idx_org_personal_owner",
            ),
        ]
        constraints = [
            # The slug grammar, held by the database as well as the validator:
            # a lower-case DNS label. Lower case is also what makes the UNIQUE
            # on ``slug`` case-insensitive — every stored slug equals its own
            # ``lower()``, so ``Acme`` beside ``acme`` cannot be written by any
            # writer, raw SQL included.
            Check("hyper_organizations_slug_grammar", Q(slug__regex=ORG_SLUG_PATTERN)),
        ]

    class TimelineConfig:
        entity_type = ORG_ENTITY
        # An organization's events belong to the organization itself.
        tenant_field = "id"
        categories = {
            LIFECYCLE: [DEACTIVATED, PENDING_DELETION],
            SUSPENSION: [SUSPENDED],
        }

    id: int = Field(primary_key=True, auto=True)
    slug: str = Field(
        unique=True,
        min_length=1,
        max_length=ORG_SLUG_MAX_LENGTH,
        pattern=ORG_SLUG_PATTERN,
    )
    name: str = Field(
        min_length=1, max_length=ORG_NAME_MAX_LENGTH, pattern=ORG_NAME_PATTERN
    )
    owner_user_id: int | None = Field(
        default=None, foreign_key=User, on_delete="SET NULL"
    )
    is_personal: bool = Field(default=False, editable=False)
    # db_default keeps the column writable by raw SQL that omits it; the
    # Python-side default_factory alone emits no DEFAULT clause. Constrained by
    # ``org_settings``, declared on the field itself: the validation engine
    # applies it wherever the field is validated — a construction, the write
    # authority's ``validate_org_field`` — and the DDL, the migration extractor
    # and every serializer see the plain ``dict`` (JSONB) underneath.
    settings: Annotated[dict[str, JSONValue], org_settings] = Field(
        default_factory=dict, db_default={}
    )
    # The organization's PUBLIC face: what an application may show to people
    # who are not members — a logo URL, a tagline, a support address. Kept in a
    # column of its own so that what is private (``settings``, readable by
    # members only) and what is public can never be served by mistake from one
    # blob, and so neither rides a session: both are read on demand, by the
    # routes that serve them. Constrained exactly as ``settings`` is.
    public_metadata: Annotated[dict[str, JSONValue], org_settings] = Field(
        default_factory=dict, db_default={}
    )


#: The organization columns no membership read, session or principal needs:
#: the two JSON blobs, up to ``ORG_SETTINGS_MAX_BYTES`` each. Every read that
#: loads organization rows only to name or check them defers these.
ORG_BLOB_COLUMNS: tuple[str, ...] = ("settings", "public_metadata")


class Membership(StatusTimelineMixin, TimestampMixin, Model):
    """A user's membership in an organization — the one "belongs to" record.

    ``state`` and ``is_default`` are ``editable=False``: they are state the
    membership write authority transitions, never a client-writable field.
    At most one membership per user may be the default, enforced by the partial
    unique index in ``Meta.indexes``.

    A suspension is an event on the membership's status timeline
    (``TimelineConfig``): when it started, who suspended the member and why,
    and when and by whom it was lifted. ``state`` is the one column every
    roster, seat count and session read filters on, and it is the projection
    the write authority maintains in the SAME transaction as the event — a
    suspension holds until it is lifted (no expiry, so nothing can end it
    without a write that also moves the column), which keeps the projection
    exact and every count a plain indexed predicate.
    """

    class TimelineConfig:
        entity_type = MEMBERSHIP_ENTITY
        # A membership's events belong to the organization it is in.
        tenant_field = "org_id"
        categories = {LIFECYCLE: [SUSPENDED]}

    class Meta:
        table = "hyper_memberships"
        # Written only by OrgService.
        write_authority = "hyperdjango.orgs.service.OrgService"
        indexes = [
            # At most one default membership per user. This is the constraint
            # that makes "a user has one active organization" true in the
            # database rather than only in the code that writes it.
            Index(
                fields=("user_id",),
                unique=True,
                where="is_default",
                name="idx_membership_default",
            ),
            # One membership per (organization, user), and one organization's
            # members in user order: the roster's keyset (``WHERE org_id = $1
            # AND user_id > $after ORDER BY user_id``) walks exactly one page
            # of it, and the seat count reads the same range, filtering on the
            # included state without a heap visit. The uniqueness is keyed
            # organization-first on purpose. Keyed user-first, as it once
            # was, it is a second two-column index over the same pair, and on
            # a table whose rows arrive interleaved across organizations the
            # planner can prefer a skip scan of it for the roster over this
            # one — reading every other organization's members to find a
            # page of one.
            Index(
                fields=("org_id", "user_id"),
                include=("state",),
                unique=True,
                name="idx_membership_org_state",
            ),
            # The other direction — which organizations a user belongs to —
            # by user alone: it cannot be walked for one organization's page,
            # so it never competes with the roster index.
            Index(fields=("user_id",), name="idx_membership_user"),
        ]

    id: int = Field(primary_key=True, auto=True)
    user_id: int = Field(foreign_key=User, on_delete="CASCADE")
    org_id: int = Field(foreign_key=Organization, on_delete="CASCADE")
    state: MembershipState = Field(default=MembershipState.ACTIVE, editable=False)
    is_default: bool = Field(default=False, editable=False)
    # Who issued the invitation this membership was accepted from. A foreign
    # key, cleared when that account is deleted: the membership outlives its
    # inviter, and a bare integer would go on naming whichever account is
    # issued that id next.
    invited_by_user_id: int | None = Field(
        default=None, foreign_key=User, on_delete="SET NULL"
    )
    joined_at: datetime | None = Field(default=None, editable=False)


#: How long a renamed organization's old slug keeps answering (with a
#: redirect) and stays reserved from every other organization.
ORG_SLUG_ALIAS_LIFETIME = timedelta(days=365)


class OrgSlugAlias(IntervalLedgerMixin, TimestampMixin, Model):
    """A slug an organization used to have, for as long as it keeps answering.

    Renaming an organization keeps its links working: the old slug becomes an
    alias for ``[valid_from, valid_until)`` — :data:`ORG_SLUG_ALIAS_LIFETIME`
    from the rename — during which a request naming it is redirected to the
    canonical slug (for the organization's own members) and no other
    organization may take it, so nobody receives traffic meant for the one that
    moved. Then it ends on its date, with no job, and the slug is free again.
    Taking the old slug back (renaming to it) ends the alias early.

    An interval ledger keyed by ``slug``: the database holds a slug to one
    alias at any instant, and the writes go through
    :meth:`~hyperdjango.orgs.service.OrgService.rename` under the slug's lock.
    """

    class Meta:
        table = "hyper_org_slug_aliases"
        # Written only by OrgService.
        write_authority = "hyperdjango.orgs.service.OrgService"
        indexes = [Index(fields=("org_id",), name="idx_org_slug_alias_org")]
        constraints = [
            # An alias reserves a slug an organization held, so it is held to
            # the same grammar — and the same case — as the slugs it reserves.
            Check(
                "hyper_org_slug_aliases_slug_grammar", Q(slug__regex=ORG_SLUG_PATTERN)
            ),
        ]

    class LedgerConfig:
        key = ("slug",)

    id: int = Field(primary_key=True, auto=True)
    org_id: int = Field(foreign_key=Organization, on_delete="CASCADE")
    slug: str = Field(
        min_length=1, max_length=ORG_SLUG_MAX_LENGTH, pattern=ORG_SLUG_PATTERN
    )


class OrgInvite(TimestampMixin, Model):
    """A pending invitation to join an organization.

    Only the invite token's hash is stored, so a database read cannot be
    replayed as an acceptance. ``role_group_id`` records the role the invitee
    receives on acceptance and is cleared if that group is deleted.

    An invitation ends in one of three ways and the row says which: accepted
    (``accepted_at``), withdrawn (``revoked_at``), or run out (``expires_at``
    in the past). Withdrawal marks rather than deletes — "who invited this
    address, and who took it back" is exactly what an audit of a mis-sent
    invitation asks, and a deleted row answers neither half.
    """

    class Meta:
        table = "hyper_org_invites"
        # Written only by OrgService.
        write_authority = "hyperdjango.orgs.service.OrgService"
        indexes = [
            # One organization's invitations, newest first: the listing with
            # its history, the export, and the prefix every per-organization
            # read of the table uses.
            Index(fields=("org_id", "id"), name="idx_org_invite_org"),
            # The ones that can still be accepted — what the listing shows by
            # default, what reserves seats and what the one-live-invitation-
            # per-recipient check reads. Finished invitations accumulate
            # without bound; this index holds only the open ones, so those
            # reads walk what is pending rather than every invitation the
            # organization ever issued. (Expiry is not in the predicate: an
            # index predicate cannot read the clock.)
            Index(
                fields=("org_id", "id"),
                where="accepted_at IS NULL AND revoked_at IS NULL",
                name="idx_org_invite_live",
            ),
        ]
        constraints = [
            # An invitation ends ONE way. Accepted and withdrawn both would be
            # a row whose state depends on which column a reader checks
            # first; the consuming UPDATE and the withdrawing UPDATE each
            # require the other column NULL, and the database holds any other
            # writer to the same.
            Check(
                "hyper_org_invites_one_outcome",
                ~(Q(accepted_at__isnull=False) & Q(revoked_at__isnull=False)),
            ),
        ]

    id: int = Field(primary_key=True, auto=True)
    org_id: int = Field(foreign_key=Organization, on_delete="CASCADE")
    email: str = Field(max_length=ORG_EMAIL_MAX_LENGTH, pattern=ORG_EMAIL_PATTERN)
    # Set when the invitation names an ACCOUNT rather than an address: an
    # existing user an administrator asked to add. Only that account may
    # accept it, whatever its email says, so consent is bound to an identity
    # instead of to an unverified attribute.
    invitee_user_id: int | None = Field(
        default=None, foreign_key=User, on_delete="CASCADE"
    )
    role_group_id: int | None = Field(
        default=None, foreign_key=Group, on_delete="SET NULL"
    )
    # The verifier for a bearer credential. ``exclude=True`` keeps it out of
    # ``to_dict()`` and so out of every serializer, export and debug shape
    # built on one: the protection lives on the model, where everything added
    # later inherits it, instead of being re-decided in each hand-written
    # response — which is a decision that only has to be forgotten once.
    token_hash: str = Field(unique=True, exclude=True)
    # Who issued it: a member, or None for a service account (an
    # organization-owned key has no user) and for an issuer whose account was
    # deleted since — the invitation's history outlives the account, it is not
    # erased with it.
    invited_by_user_id: int | None = Field(
        default=None, foreign_key=User, on_delete="SET NULL"
    )
    expires_at: datetime = Field()
    accepted_at: datetime | None = Field(default=None)
    revoked_at: datetime | None = Field(default=None)
    revoked_by_user_id: int | None = Field(
        default=None, foreign_key=User, on_delete="SET NULL"
    )


def invite_state(invite: OrgInvite) -> str:
    """Where one invitation ended up: pending, accepted, revoked or expired.

    Derived from the row and the clock rather than stored, so it cannot go
    stale the way a status column does the moment an expiry passes. Named once
    here because the JSON API, the invitation preview, the admin listing and
    the command line all answer the same question and must answer it
    identically.

    Order matters: an invitation that was accepted and whose window has since
    closed is ACCEPTED — what happened to it is more informative than what
    later became true of a window nobody is waiting on.

    A naive ``expires_at`` names no instant and is refused with ``ValueError``
    (:func:`hyperdjango.civil.utc_instant`, the one naive rule) — never read
    as UTC.
    """
    if invite.accepted_at is not None:
        return "accepted"
    if invite.revoked_at is not None:
        return "revoked"
    expires = utc_instant(invite.expires_at, "invitation expires_at")
    return "expired" if expires <= utc_now() else "pending"


#: A plan name as a period stores it: a code-declared registry name.
ORG_PLAN_NAME_MAX_LENGTH = 128
#: A billing provider's identifier for the subscription, stored uninterpreted.
ORG_EXTERNAL_REF_MAX_LENGTH = 255


class SubscriptionPeriod(IntervalLedgerMixin, TimestampMixin, Model):
    """One period of an organization's binding to a plan: ``[valid_from, valid_until)``.

    A subscription is not a row that says what is true now; it is the ledger of
    periods, and what holds now is the period containing now
    (``SubscriptionPeriod.objects.filter(org_id=...).current()``). A trial is a
    period that ends on its date — at that instant nothing holds and the
    organization is on the default plan, with no job to run and no status to
    flip. A plan change, a conversion, a payment failing into dunning, a
    recovery: each closes the period that held and opens the next at the same
    instant (``replace``), recording who ended it and why. A cancellation
    closes it. The periods are what a charge run rates usage between, and the
    history an operator reads when a customer asks what they were on in May.

    ``plan`` names a code-declared plan; ``seats`` is the seat count the period
    grants (``0`` unlimited); ``external_ref`` is a billing-provider identifier
    the framework stores and never interprets. No price is stored here.

    The database holds the ledger to one period at a time per organization
    (the mixin's exclusion constraint), and a trial to an end (the CHECK
    below): a TRIALING period with no ``valid_until`` would be a trial that
    never ends, which is exactly what this table exists to make impossible.
    Every write goes through :mod:`hyperdjango.orgs.plans`, under the
    organization's ledger lock.
    """

    class Meta:
        table = "hyper_subscription_periods"
        # Opened and closed by the plan module only.
        write_authority = "hyperdjango.orgs.plans"
        indexes = [
            # The history read — one organization's periods, newest first.
            Index(fields=("org_id", "-valid_from"), name="idx_subperiod_org"),
        ]
        constraints = [
            Check(
                "hyper_subscription_periods_trial_ends",
                ~Q(state=SubscriptionState.TRIALING) | Q(valid_until__isnull=False),
            ),
            Check("hyper_subscription_periods_seats", Q(seats__gte=0)),
        ]

    class LedgerConfig:
        key = ("org_id",)

    id: int = Field(primary_key=True, auto=True)
    org_id: int = Field(foreign_key=Organization, on_delete="CASCADE")
    plan: str = Field(min_length=1, max_length=ORG_PLAN_NAME_MAX_LENGTH)
    state: SubscriptionState = Field(default=SubscriptionState.ACTIVE)
    seats: int = Field(default=0, ge=0)
    external_ref: str = Field(default="", max_length=ORG_EXTERNAL_REF_MAX_LENGTH)


# ── Organization table management ────────────────────────────────────────
# All DDL comes from the Model definitions above via provision_tables().

# FK-safe creation order (parents before children).
ORG_MODELS: list[type] = [
    Organization,
    Membership,
    OrgSlugAlias,
    OrgInvite,
    SubscriptionPeriod,
]


#: Platform tables the organization layer writes but does not own: the status
#: timeline its lifecycle events live on. Provisioned with the layer's own
#: tables; never dropped with them — other subsystems keep their statuses
#: there too.
ORG_SHARED_MODELS: list[type] = [StatusEvent]


async def ensure_org_tables(db=None) -> None:
    """Create all organization tables from Model definitions + compound indexes.

    Safe to call repeatedly. Also provisions the status-timeline table the
    lifecycle events are written to. A database created before a model gained
    a column is repaired, additively, before the indexes over that column are
    asked for, rather than left failing on the first write that names it
    (:func:`~hyperdjango.migrations.provision_tables`). Models are the single
    source of truth.
    """
    if db is None:
        db = get_db()
    await provision_tables(db, [*ORG_MODELS, *ORG_SHARED_MODELS])


async def drop_org_tables(db=None) -> None:
    """Drop all organization tables in FK-safe order (children before parents).

    The organizations' and memberships' own events are deleted from the
    shared status timeline with them: the ids are reissued once the tables are
    recreated, and an event left behind would take the NEXT organization with
    that id out of service.
    """
    if db is None:
        db = get_db()
    for model_cls in reversed(ORG_MODELS):
        table = model_cls._meta.table
        await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
    if await db.query_val(
        "SELECT to_regclass($1) IS NOT NULL", StatusEvent._meta.table
    ):
        await db.execute(
            f"DELETE FROM {StatusEvent._meta.table} "  # noqa: S608 — table name from the model
            "WHERE entity_type = ANY($1::text[])",
            [ORG_ENTITY, MEMBERSHIP_ENTITY],
        )


def ensure_org_tables_sync(cursor) -> None:
    """Sync version for Django test compatibility.

    Uses generate_ddl_for_model() — same single source of truth as the
    async version. No duplicated DDL logic.
    """
    for model_cls in (*ORG_MODELS, *ORG_SHARED_MODELS):
        for sql in generate_ddl_for_model(model_cls):
            cursor.execute(sql)


def drop_org_tables_sync(cursor) -> None:
    """Sync drop for Django test compatibility."""
    for model_cls in reversed(ORG_MODELS):
        table = model_cls._meta.table
        cursor.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
    cursor.execute("SELECT to_regclass(%s) IS NOT NULL", [StatusEvent._meta.table])
    (present,) = cursor.fetchone()
    if present:
        cursor.execute(
            f"DELETE FROM {StatusEvent._meta.table} "  # noqa: S608 — table name from the model
            "WHERE entity_type IN (%s, %s)",
            [ORG_ENTITY, MEMBERSHIP_ENTITY],
        )


def validate_org_field(model: type[Model], field_name: str, value):
    """``value`` through the validator declared on ``model.field_name``.

    The write authority's one way to check a value before writing it — the
    same compiled validator a constructor runs, callables declared with
    ``Annotated`` included, so an update is refused by exactly the
    declaration that refuses a create. Raises ``ValueError`` (a
    ``ValidationError`` or the field's own callable refusal) naming the field.
    """
    return model.__dhi_validators__[field_name](value)


__all__ = [
    "ORG_BLOB_COLUMNS",
    "ORG_EMAIL_MAX_LENGTH",
    "DEACTIVATED",
    "LIFECYCLE",
    "MEMBERSHIP_ENTITY",
    "ORG_ENTITY",
    "ORG_MODELS",
    "ORG_REASON_MAX_LENGTH",
    "ORG_SHARED_MODELS",
    "PENDING_DELETION",
    "SUSPENDED",
    "SUSPENSION",
    "ORG_NAME_MAX_LENGTH",
    "ORG_SETTINGS_MAX_BYTES",
    "ORG_SLUG_MAX_LENGTH",
    "Membership",
    "MembershipState",
    "ORG_SLUG_ALIAS_LIFETIME",
    "OrgInvite",
    "OrgSlugAlias",
    "Organization",
    "ORG_EXTERNAL_REF_MAX_LENGTH",
    "ORG_PLAN_NAME_MAX_LENGTH",
    "SubscriptionPeriod",
    "SubscriptionState",
    "drop_org_tables",
    "drop_org_tables_sync",
    "ensure_org_tables",
    "ensure_org_tables_sync",
    "invite_state",
    "org_settings",
    "settings_key_refusal",
    "settings_value_refusal",
    "validate_org_field",
]
