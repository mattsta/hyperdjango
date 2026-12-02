"""Request and response shapes for the organization JSON API.

Every body the mounted router accepts and every body it returns is declared
here as a :class:`~hyperdjango.serializers.Serializer`, for two reasons that
are really one reason.

**The document is the contract.** ``openapi.py`` reads these classes through
``@api_input``/``@api_output`` and emits real component schemas, so a consumer
of ``GET /openapi.json`` learns that ``POST /orgs/`` wants ``{slug, name}``,
that ``slug`` is required and at most 100 characters, and what comes back.
Before these existed the generator had nothing to read and described every
request and response as ``{"type": "object"}`` — a document that told a client
the path and the summary sentence and nothing else.

**The refusal is per-field.** A body that fails validation is one
``HTTPException(400, "Validation failed", errors={...})``, which the error
layer renders as the platform's unified ``{"detail", "status", "errors"}``
shape with a message per field — the same shape every other validating surface
in the platform emits — instead of a flat sentence naming whichever field
happened to be checked first.

The read shapes are used to BUILD the responses, not merely to describe them:
a response the document promises and the handler assembles by hand drift apart
the first time a field is added to one and not the other.

Usage:
    from hyperdjango.orgs.serializers import OrgCreateRequest
    from hyperdjango.serializers import read_serializer_body

    payload = await read_serializer_body(request, OrgCreateRequest)
    payload["slug"]
"""

from datetime import datetime
from typing import Any

from hyperdjango.auth.user import User
from hyperdjango.limits import max_in_list
from hyperdjango.models import row_id_ceiling
from hyperdjango.orgs.models import (
    ORG_EMAIL_MAX_LENGTH,
    ORG_NAME_MAX_LENGTH,
    ORG_REASON_MAX_LENGTH,
    ORG_SLUG_MAX_LENGTH,
    SubscriptionPeriod,
    invite_state,
    settings_key_refusal,
    settings_value_refusal,
)
from hyperdjango.rest import EmailField, TypedField
from hyperdjango.serializers import (
    SERIALIZER_REFUSAL_DETAIL,
    Serializer,
    SerializerField,
)
from hyperdjango.types import JSONValue
from hyperdjango.validation.core.coercion import format_datetime

# The one detail a validation refusal carries; which field to change is in the
# ``errors`` map beside it, never in this sentence.
VALIDATION_DETAIL = SERIALIZER_REFUSAL_DETAIL


def _moment(value: datetime | None) -> str | None:
    """One stored timestamp as ISO-8601, or None. A timestamptz column
    hydrates to a UTC instant (a fixed offset), so ``isoformat()`` is its
    whole text; ``format_datetime`` writes that text natively, off the libc
    locale lock ``isoformat()`` takes per number."""
    return None if value is None else format_datetime(value)


class RoleListField(TypedField):
    """A list of RBAC role names.

    The generic serializer machinery type-checks scalars only, so a field
    annotated ``list[str]`` would accept ``"owner"`` or ``[1, 2]`` and hand
    either to the membership write authority. Role names land in a role grant,
    so the shape is checked before it gets there and a bad one names the field
    it came from.
    """

    def to_internal_value(self, data: Any) -> list[str]:
        if not isinstance(data, list):
            raise ValueError("Expected a list of role names")
        # Every name in the list becomes one role grant, so the field bounds
        # the count itself; a consumer that skips the routes layer is bounded
        # all the same.
        ceiling = max_in_list()
        if len(data) > ceiling:
            raise ValueError(f"At most {ceiling} roles may be named; got {len(data)}")
        for item in data:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("Every role must be a non-empty name")
        return list(data)


class EmailListField(TypedField):
    """A list of invitation addresses, bounded in count and length.

    Each address's own validity is the write authority's to judge — a bulk
    invitation reports a malformed address in its result rather than refusing
    the batch — so the field checks only the shape: a list of strings, at most
    ``REQUEST_MAX_IN_LIST`` of them, none longer than an address can be.
    """

    def to_internal_value(self, data: Any) -> list[str]:
        if not isinstance(data, list) or not data:
            raise ValueError("Expected a non-empty list of email addresses")
        ceiling = max_in_list()
        if len(data) > ceiling:
            raise ValueError(f"At most {ceiling} addresses; got {len(data)}")
        for item in data:
            if not isinstance(item, str) or len(item) > ORG_EMAIL_MAX_LENGTH:
                raise ValueError(
                    f"Every address must be a string of at most "
                    f"{ORG_EMAIL_MAX_LENGTH} characters"
                )
        return list(data)


class SettingsPatchField(TypedField):
    """A patch of an organization's free-form settings.

    A field annotated ``dict[str, object]`` would pass the scalar type check
    for a list, a string or a mapping with integer keys, and hand any of them
    to the write authority — which merges the patch into a JSONB column. The
    shape is checked here instead, and a bad one names the field it came from.

    The keys belong to the application and the framework declares none of
    them; what it does declare, on ``Organization.settings``, is what a key
    and a value may BE — a bounded printable key, a value JSONB can hold — and
    the same two checks run here, so a body is refused in the model's words.
    A ``None`` value is meaningful rather than missing — it removes the key.
    """

    def to_internal_value(self, data: Any) -> dict[str, JSONValue]:
        # A frozendict is a mapping, read into the dict this field holds.
        if not isinstance(data, (dict, frozendict)):
            raise ValueError("Expected an object of settings keys")
        for key, value in data.items():
            refusal = settings_key_refusal(key)
            if refusal is None and value is not None:
                refusal = settings_value_refusal(key, value)
            if refusal is not None:
                raise ValueError(refusal)
        return dict(data)


# ── Write shapes ─────────────────────────────────────────────────────────


class OrgCreateRequest(Serializer):
    """The body of ``POST /orgs/``."""

    # The bounds are the model's own (``Organization.slug`` / ``.name``), so a
    # body is refused here by the declaration the write authority enforces.
    slug: str = SerializerField(
        min_length=1,
        max_length=ORG_SLUG_MAX_LENGTH,
        help_text="Desired slug; canonicalized to [a-z0-9-] (ASCII only).",
    )
    name: str = SerializerField(
        required=False,
        default="",
        max_length=ORG_NAME_MAX_LENGTH,
        help_text="Display name.",
    )
    plan: str | None = SerializerField(
        required=False,
        max_length=100,
        help_text="Plan to subscribe to; the registry default when omitted.",
    )


class OrgRenameRequest(Serializer):
    """The body of ``PATCH /orgs/{slug}`` — a new name, a new slug, or both.

    Bounded by the model's own declarations, like a creation's."""

    name: str | None = SerializerField(
        required=False,
        max_length=ORG_NAME_MAX_LENGTH,
        help_text="The new display name.",
    )
    slug: str | None = SerializerField(
        required=False,
        max_length=ORG_SLUG_MAX_LENGTH,
        help_text="The new slug; the old one redirects for a year.",
    )
    reason: str = SerializerField(
        required=False,
        default="",
        max_length=ORG_REASON_MAX_LENGTH,
        help_text="Why, for the audit trail.",
    )


#: The largest id the account table's key holds: a body's user id past it
#: names no account and is refused by name instead of overflowing the bind.
_USER_ID_MAX = row_id_ceiling(User)


class MemberAddRequest(Serializer):
    """The body of ``POST /orgs/{slug}/members``."""

    user_id: int = SerializerField(
        min_value=1, max_value=_USER_ID_MAX, help_text="The user to admit."
    )
    # Absent means the default role set; an explicitly empty list means none.
    roles: list[str] = RoleListField(required=False)


class MemberRolesRequest(Serializer):
    """The body of ``PATCH /orgs/{slug}/members/{user_id}/roles``."""

    # The COMPLETE role set to replace the member's with, not an addition.
    roles: list[str] = RoleListField()


class InviteRequest(Serializer):
    """The body of ``POST /orgs/{slug}/invites``."""

    email: str = EmailField()
    # The roles the invitee receives on acceptance.
    roles: list[str] = RoleListField(required=False)


class InviteAcceptRequest(Serializer):
    """The body of ``POST /invites/accept``."""

    token: str = SerializerField(
        min_length=1, max_length=512, help_text="The raw invitation token."
    )


class LifecycleReasonRequest(Serializer):
    """The body of a lifecycle change — deactivating the organization,
    suspending or reactivating a member: why, for the history."""

    reason: str = SerializerField(
        required=False,
        default="",
        max_length=ORG_REASON_MAX_LENGTH,
        help_text="Why — recorded on the status timeline and the audit trail.",
    )


class MemberStateSerializer(Serializer):
    """A member suspended or reactivated: where the membership stands now."""

    org_id: int = SerializerField(read_only=True)
    user_id: int = SerializerField(read_only=True)
    state: str = SerializerField(read_only=True)


class OrgLifecycleSerializer(Serializer):
    """``POST /orgs/{slug}/deactivate`` — the organization and its new state."""

    org_id: int = SerializerField(read_only=True)
    slug: str = SerializerField(read_only=True)
    state: str = SerializerField(read_only=True)


class DeletionScheduleSerializer(Serializer):
    """A scheduled deletion: the organization and when it is purged."""

    org_id: int = SerializerField(read_only=True)
    slug: str = SerializerField(read_only=True)
    state: str = SerializerField(read_only=True)
    purge_after: str | None = SerializerField(
        read_only=True,
        help_text="When the organization is deleted, ISO-8601; null once cancelled.",
    )


class LifecycleEventSerializer(Serializer):
    """One event of an organization's service history."""

    category: str = SerializerField(read_only=True)
    status: str = SerializerField(read_only=True)
    since: str | None = SerializerField(read_only=True)
    ended_at: str | None = SerializerField(read_only=True)
    reason: str = SerializerField(read_only=True)
    end_reason: str = SerializerField(read_only=True)
    actor_id: int | None = SerializerField(read_only=True)
    ended_by: int | None = SerializerField(read_only=True)

    def get_since(self, obj) -> str | None:
        return _moment(obj.since)

    def get_ended_at(self, obj) -> str | None:
        return _moment(obj.ended_at)


class TransferRequest(Serializer):
    """The body of ``POST /orgs/{slug}/transfer``."""

    user_id: int = SerializerField(
        min_value=1,
        max_value=_USER_ID_MAX,
        help_text="The active member to transfer ownership to.",
    )


class APIKeyCreateRequest(Serializer):
    """The body of ``POST /orgs/{slug}/keys``."""

    name: str = SerializerField(
        min_length=1, max_length=200, help_text="Human label for the key."
    )
    scopes: str = SerializerField(
        required=False, default="*", max_length=500, help_text="Scope expression."
    )
    expires_at: str | None = SerializerField(
        required=False, help_text="ISO-8601 expiry; the key never expires when absent."
    )
    service_role: str | None = SerializerField(
        required=False,
        max_length=63,
        help_text="Mint a service account: an organization-owned key acting as "
        "this role (apikey.manage; a role you could grant; never owner).",
    )


class APIKeyRotateRequest(Serializer):
    """The body of ``POST /orgs/{slug}/keys/{key_id}/rotate``."""

    overlap_seconds: int = SerializerField(
        min_value=0,
        max_value=2_592_000,
        help_text="How long the old key keeps working beside the new one.",
    )
    expires_at: str | None = SerializerField(
        required=False, help_text="The NEW key's ISO-8601 expiry; never when absent."
    )


class SettingsPatchRequest(Serializer):
    """The body of ``PATCH /orgs/{slug}/settings``."""

    # Shallow patches, not replacements: a key the body omits is left alone,
    # and a key whose value is null is removed. Either map may be omitted; a
    # body naming neither is refused by the service.
    settings: dict[str, JSONValue] = SettingsPatchField(required=False)
    # The organization's public face — what an application may show to people
    # who are not members. Never put anything private here.
    public_metadata: dict[str, JSONValue] = SettingsPatchField(required=False)


class PlanSetRequest(Serializer):
    """The body of ``PUT /orgs/{slug}/plan``."""

    # No seats and no state: a seat override and a subscription state are
    # the operator's writes (subscription.admin), never the customer's.
    plan: str = SerializerField(
        min_length=1,
        max_length=100,
        help_text="A self-serve plan the registry declares.",
    )


# ── Read shapes ──────────────────────────────────────────────────────────


class OrganizationSerializer(Serializer):
    """One organization, as the API renders it.

    Every organization a route renders this way is one the caller is acting
    in, so it is in service; its lifecycle history is the audit route's.
    """

    id: int = SerializerField(read_only=True)
    slug: str = SerializerField(read_only=True)
    name: str = SerializerField(read_only=True)
    is_personal: bool = SerializerField(read_only=True)
    owner_user_id: int | None = SerializerField(read_only=True)


class OrgMembershipEntrySerializer(Serializer):
    """One entry of the session's materialized membership set."""

    id: int = SerializerField(read_only=True)
    slug: str = SerializerField(read_only=True)
    name: str = SerializerField(read_only=True)
    default: bool = SerializerField(read_only=True)
    roles: list[str] = SerializerField(read_only=True)


class OrgListSerializer(Serializer):
    """``GET /orgs/`` — the caller's memberships, straight from the session."""

    orgs: list[OrgMembershipEntrySerializer] = SerializerField(read_only=True)
    active_org_id: int | None = SerializerField(read_only=True)
    # How many memberships exist, which differs from len(orgs) only when the
    # session cap truncated the list — the one fact the list cannot carry.
    orgs_total: int = SerializerField(read_only=True)


class OrgLeaveSerializer(Serializer):
    """``POST /orgs/{slug}/leave`` — what the caller holds now.

    The organization they left is named so a client can confirm which one
    went; the rest is the rebuilt session's own membership set, because the
    question the instant somebody leaves is where to send them next, and the
    session that the response's cookie carries already answers it.
    """

    left_org_id: int = SerializerField(read_only=True)
    left_slug: str = SerializerField(read_only=True)
    active_org_id: int | None = SerializerField(read_only=True)
    orgs: list[OrgMembershipEntrySerializer] = SerializerField(read_only=True)


class OrgSwitchSerializer(Serializer):
    """``POST /orgs/{slug}/switch`` — the organization now active."""

    active_org_id: int | None = SerializerField(read_only=True)
    org: OrganizationSerializer = SerializerField(read_only=True)
    org_roles: list[str] = SerializerField(read_only=True)


class MembershipSerializer(Serializer):
    """One membership, with the roles it holds inside its organization.

    ``roles`` comes from the serializer context rather than the row, because
    role grants live in the RBAC tables and are read for the whole page in one
    query — never per membership.
    """

    user_id: int = SerializerField(read_only=True)
    org_id: int = SerializerField(read_only=True)
    state: str = SerializerField(read_only=True)
    is_default: bool = SerializerField(read_only=True)
    joined_at: str | None = SerializerField(read_only=True)
    roles: list[str] = SerializerField(read_only=True)

    def get_state(self, obj) -> str:
        return obj.state.value

    def get_joined_at(self, obj) -> str | None:
        # A stored timestamptz instant (UTC): its isoformat() is its whole text.
        moment = obj.joined_at
        return None if moment is None else format_datetime(moment)

    def get_roles(self, obj) -> list[str]:
        by_user: dict[int, list[str]] = self.context["roles"]
        return by_user.get(obj.user_id, [])


class RosterEntrySerializer(Serializer):
    """One member of a roster: who they are, their state and their roles.

    ``email`` is empty for a caller not shown members' addresses.
    """

    user_id: int = SerializerField(read_only=True)
    username: str = SerializerField(read_only=True)
    email: str = SerializerField(read_only=True)
    display_name: str = SerializerField(read_only=True)
    state: str = SerializerField(read_only=True)
    is_default: bool = SerializerField(read_only=True)
    joined_at: str | None = SerializerField(read_only=True)
    roles: list[str] = SerializerField(read_only=True)

    def get_state(self, obj) -> str:
        return obj.state.value

    def get_joined_at(self, obj) -> str | None:
        return _moment(obj.joined_at)

    def get_roles(self, obj) -> list[str]:
        return list(obj.roles)


class RosterPageSerializer(Serializer):
    """``GET /orgs/{slug}/members`` — one keyset page of the roster."""

    org_id: int = SerializerField(read_only=True)
    results: list[RosterEntrySerializer] = SerializerField(read_only=True)
    next_cursor: str | None = SerializerField(
        read_only=True,
        help_text="Pass as ?cursor= for the next page; null on the last.",
    )


class MemberRolesSerializer(Serializer):
    """``PATCH .../roles`` — the member's roles after the replacement."""

    org_id: int = SerializerField(read_only=True)
    user_id: int = SerializerField(read_only=True)
    roles: list[str] = SerializerField(read_only=True)


class InviteSerializer(Serializer):
    """``POST /orgs/{slug}/invites`` — the invitation and its one raw token.

    The token is not a column: it exists only in the response that mints it, so
    it comes from the serializer context rather than the row. When the
    application configured an invitation delivery it is null: the delivery
    carried it to the invitee and the inviter never holds it.
    """

    id: int = SerializerField(read_only=True)
    org_id: int = SerializerField(read_only=True)
    email: str = SerializerField(read_only=True)
    expires_at: str | None = SerializerField(read_only=True)
    token: str | None = SerializerField(
        read_only=True,
        help_text="Returned once, only when no delivery is configured; only its "
        "hash is stored.",
    )
    delivered: bool = SerializerField(
        read_only=True,
        help_text="True when the server's invitation delivery sends it.",
    )

    def get_expires_at(self, obj) -> str | None:
        return _moment(obj.expires_at)

    def get_token(self, obj) -> str | None:
        raw: str | None = self.context["token"]
        return raw

    def get_delivered(self, obj) -> bool:
        return self.context["token"] is None


class InviteManyRequest(Serializer):
    """The body of ``POST /orgs/{slug}/invites/bulk``."""

    emails: list[str] = EmailListField()
    # The role every address receives on acceptance.
    roles: list[str] = RoleListField(required=False)


class InviteOutcomeSerializer(Serializer):
    """One address's outcome in a bulk invitation."""

    email: str = SerializerField(read_only=True)
    invite_id: int | None = SerializerField(read_only=True)
    expires_at: str | None = SerializerField(read_only=True)
    token: str | None = SerializerField(
        read_only=True, help_text="Only when no delivery is configured."
    )
    error: str = SerializerField(
        read_only=True, help_text="Why this address was refused; empty on success."
    )

    def get_invite_id(self, obj) -> int | None:
        return None if obj.invite is None else obj.invite.id

    def get_expires_at(self, obj) -> str | None:
        return None if obj.invite is None else _moment(obj.invite.expires_at)


class InviteManySerializer(Serializer):
    """``POST /orgs/{slug}/invites/bulk`` — one outcome per address, in order."""

    org_id: int = SerializerField(read_only=True)
    results: list[InviteOutcomeSerializer] = SerializerField(read_only=True)


class InvitePreviewRequest(Serializer):
    """The body of ``POST /invites/preview``."""

    token: str = SerializerField(
        min_length=1, max_length=512, help_text="The raw invitation token."
    )


class InvitePreviewSerializer(Serializer):
    """``POST /invites/preview`` — what an invitation link shows before
    sign-in: the organization, who invited, the role, whether it is live."""

    org_slug: str = SerializerField(read_only=True)
    org_name: str = SerializerField(read_only=True)
    inviter_name: str = SerializerField(read_only=True)
    role: str = SerializerField(read_only=True)
    expires_at: str | None = SerializerField(read_only=True)
    state: str = SerializerField(
        read_only=True, help_text="pending, accepted, revoked or expired."
    )

    def get_expires_at(self, obj) -> str | None:
        return _moment(obj.expires_at)


class OrgSettingsSerializer(Serializer):
    """``GET``/``PATCH /orgs/{slug}/settings`` — both settings maps.

    The whole maps are returned rather than the patch, because the answer to
    "what did that write leave behind" is the only one a caller can act on: a
    shallow merge means the result depends on what was already there.
    ``settings`` is the organization's private configuration, shown only to
    its members; ``public_metadata`` is what the application may show anyone.
    """

    org_id: int = SerializerField(read_only=True, source="id")
    slug: str = SerializerField(read_only=True)
    settings: dict[str, JSONValue] = SerializerField(read_only=True)
    public_metadata: dict[str, JSONValue] = SerializerField(read_only=True)


class OrgPublicProfileSerializer(Serializer):
    """An organization's public profile — no settings, no members."""

    id: int = SerializerField(read_only=True)
    slug: str = SerializerField(read_only=True)
    name: str = SerializerField(read_only=True)
    public_metadata: dict[str, JSONValue] = SerializerField(read_only=True)


class PendingInviteSerializer(Serializer):
    """One invitation in a listing — everything except a usable credential.

    There is no ``token`` field and no ``token_hash`` field. The raw token
    exists once, in the response that minted it; the hash is excluded on the
    model itself, so nothing built on it can render one by accident.

    ``state`` is the one question a listing is opened to answer — whether this
    invitation can still be accepted — and it is derived rather than stored,
    because "expired" is a fact about the clock and not about the row.
    """

    id: int = SerializerField(read_only=True)
    org_id: int = SerializerField(read_only=True)
    email: str = SerializerField(read_only=True)
    invitee_user_id: int | None = SerializerField(
        read_only=True,
        help_text="The account an account invitation names; null for an "
        "invitation to an address.",
    )
    role: str = SerializerField(
        read_only=True,
        help_text="The role the invitee receives on acceptance, by its catalog name.",
    )
    invited_by_user_id: int | None = SerializerField(read_only=True)
    expires_at: str | None = SerializerField(read_only=True)
    accepted_at: str | None = SerializerField(read_only=True)
    revoked_at: str | None = SerializerField(read_only=True)
    state: str = SerializerField(
        read_only=True,
        help_text="pending, accepted, revoked or expired.",
    )

    def get_expires_at(self, obj) -> str | None:
        return _moment(obj.expires_at)

    def get_accepted_at(self, obj) -> str | None:
        return _moment(obj.accepted_at)

    def get_revoked_at(self, obj) -> str | None:
        return _moment(obj.revoked_at)

    def get_state(self, obj) -> str:
        return invite_state(obj)

    def get_role(self, obj) -> str:
        # The page's role names, read in one statement by the handler
        # (``OrgService.invite_role_names``) — the row carries a group id, which
        # is an RBAC internal a client can neither display nor act on.
        names: dict[int, str] = self.context["roles"]
        return names[obj.id]


class InviteListSerializer(Serializer):
    """``GET /orgs/{slug}/invites``."""

    org_id: int = SerializerField(read_only=True)
    results: list[PendingInviteSerializer] = SerializerField(read_only=True)
    next_cursor: str | None = SerializerField(
        read_only=True,
        help_text="Pass as ?cursor= for the next (older) page; null on the last.",
    )


class AccountInviteListSerializer(Serializer):
    """``GET /invites/pending`` — the live invitations naming the caller."""

    invites: list[PendingInviteSerializer] = SerializerField(read_only=True)


class APIKeySerializer(Serializer):
    """One API key WITHOUT its hash.

    ``key_hash`` is the verifier; rendering it would turn a listing into a
    credential dump. The display prefix is what a human recognizes a key by.
    """

    id: int = SerializerField(read_only=True)
    name: str = SerializerField(read_only=True)
    key_prefix: str = SerializerField(read_only=True)
    org_id: int = SerializerField(read_only=True)
    created_by_user_id: int | None = SerializerField(read_only=True)
    scopes: str = SerializerField(read_only=True)
    is_active: bool = SerializerField(read_only=True)
    last_used_at: str | None = SerializerField(read_only=True)
    expires_at: str | None = SerializerField(
        read_only=True,
        help_text="When the key stops authenticating, ISO-8601; null for never.",
    )
    org_owned: bool = SerializerField(
        read_only=True, help_text="Issued to the organization, not a member."
    )
    service_role: str = SerializerField(
        read_only=True,
        help_text="The role a service account acts as; empty for a member's key.",
    )
    rotated_from_id: int | None = SerializerField(read_only=True)
    superseded_at: str | None = SerializerField(
        read_only=True,
        help_text="When a rotation replaced it; it works until expires_at.",
    )

    def get_expires_at(self, obj) -> str | None:
        return _moment(obj.expires_at)

    def get_superseded_at(self, obj) -> str | None:
        return _moment(obj.superseded_at)

    def get_last_used_at(self, obj) -> str | None:
        # A stored timestamptz instant (UTC): its isoformat() is its whole text.
        moment = obj.last_used_at
        return None if moment is None else format_datetime(moment)


class APIKeyCreatedSerializer(APIKeySerializer):
    """A freshly minted key, with the raw secret the database never stores.

    The secret is not a column — the row keeps a hash — so it comes from the
    serializer context, which is the only place it exists.
    """

    key: str = SerializerField(
        read_only=True, help_text="The raw key; shown exactly once."
    )

    def get_key(self, obj) -> str:
        raw: str = self.context["key"]
        return raw


class APIKeyRotatedSerializer(APIKeyCreatedSerializer):
    """``POST .../keys/{key_id}/rotate`` — the successor, its raw key once,
    and when the replaced key stops working."""

    previous_expires_at: str | None = SerializerField(
        read_only=True,
        help_text="When the replaced key stops authenticating.",
    )

    def get_previous_expires_at(self, obj) -> str | None:
        moment: datetime | None = self.context["previous_expires_at"]
        return _moment(moment)


class APIKeyListSerializer(Serializer):
    """``GET /orgs/{slug}/keys``."""

    org_id: int = SerializerField(read_only=True)
    results: list[APIKeySerializer] = SerializerField(read_only=True)
    next_cursor: str | None = SerializerField(
        read_only=True,
        help_text="Pass as ?cursor= for the next page; null on the last.",
    )


class PermissionListField(TypedField):
    """A list of ``model.codename`` permission names, bounded in count.

    Which permissions a role may carry is the write authority's to judge (the
    actor's own, existing, never an operator's); the field checks the shape.
    """

    def to_internal_value(self, data: Any) -> list[str]:
        if not isinstance(data, list):
            raise ValueError("Expected a list of permission names")
        ceiling = max_in_list()
        if len(data) > ceiling:
            raise ValueError(f"At most {ceiling} permissions; got {len(data)}")
        for item in data:
            if not isinstance(item, str) or "." not in item:
                raise ValueError("Every permission is a model.codename name")
        return list(data)


class RoleCreateRequest(Serializer):
    """The body of ``POST /orgs/{slug}/roles``."""

    name: str = SerializerField(
        min_length=1, max_length=63, help_text="A new lowercase role name."
    )
    rank: int = SerializerField(
        min_value=1,
        max_value=99,
        help_text="Strictly below the caller's own rank in the organization.",
    )
    permissions: list[str] = PermissionListField(required=False)


class RoleUpdateRequest(Serializer):
    """The body of ``PATCH /orgs/{slug}/roles/{name}``."""

    rank: int | None = SerializerField(required=False, min_value=1, max_value=99)
    # The COMPLETE permission set to replace the role's with.
    permissions: list[str] = PermissionListField(required=False)


class RoleSerializer(Serializer):
    """One role of the organization's catalog."""

    name: str = SerializerField(read_only=True)
    rank: int = SerializerField(read_only=True)
    permissions: list[str] = SerializerField(read_only=True)
    assignable: bool = SerializerField(
        read_only=True, help_text="Whether the caller may confer it."
    )
    owned: bool = SerializerField(
        read_only=True, help_text="Defined by the organization, not the catalog."
    )

    def get_permissions(self, obj) -> list[str]:
        return list(obj.permissions)


class RoleCatalogSerializer(Serializer):
    """``GET /orgs/{slug}/roles`` — the roles the organization may grant."""

    org_id: int = SerializerField(read_only=True)
    roles: list[RoleSerializer] = SerializerField(read_only=True)


class AuditEntrySerializer(Serializer):
    """One event of an organization's activity trail
    (:class:`~hyperdjango.audit.ActivityEvent`)."""

    id: int = SerializerField(read_only=True)
    verb: str = SerializerField(read_only=True)
    target_type: str = SerializerField(read_only=True)
    target_id: str = SerializerField(
        read_only=True,
        help_text="The target's key in its canonical spelling: an integer id's "
        "decimal digits, a text key, or a composite key's JSON array.",
    )
    actor_id: int | None = SerializerField(read_only=True)
    actor_username: str = SerializerField(
        read_only=True,
        help_text="The name the actor acted under, as it was at the event.",
    )
    via: str = SerializerField(read_only=True)
    outcome: str = SerializerField(read_only=True)
    detail: dict[str, JSONValue] = SerializerField(read_only=True)
    created_at: str | None = SerializerField(read_only=True)

    def get_created_at(self, obj) -> str | None:
        return _moment(obj.created_at)


class AuditPageSerializer(Serializer):
    """``GET /orgs/{slug}/audit`` — one page of the trail, newest first."""

    org_id: int = SerializerField(read_only=True)
    results: list[AuditEntrySerializer] = SerializerField(read_only=True)
    lifecycle: list[LifecycleEventSerializer] = SerializerField(
        read_only=True,
        help_text="The organization's service history — deactivations, "
        "suspensions, scheduled deletions, each with who and why — newest "
        "first; on the first page only.",
    )
    next_cursor: str | None = SerializerField(
        read_only=True,
        help_text="Pass as ?cursor= for the next (older) page; null on the last.",
    )


class UsageAggregateSerializer(Serializer):
    """One metering aggregate, flattened for JSON."""

    dimension: str = SerializerField(read_only=True, source="dimension_name")
    unit: str = SerializerField(read_only=True)
    sum: float = SerializerField(read_only=True, source="value_sum")
    count: int = SerializerField(read_only=True, source="value_count")
    min: float | None = SerializerField(read_only=True, source="value_min")
    max: float | None = SerializerField(read_only=True, source="value_max")
    last: float | None = SerializerField(read_only=True, source="value_last")


class UsageReportSerializer(Serializer):
    """``GET /orgs/{slug}/usage`` — the organization total and its breakdown."""

    org_id: int = SerializerField(read_only=True)
    meter: str = SerializerField(read_only=True)
    dimension: str = SerializerField(read_only=True)
    period: str = SerializerField(read_only=True)
    start: str = SerializerField(read_only=True)
    end: str = SerializerField(read_only=True)
    total: UsageAggregateSerializer = SerializerField(read_only=True)
    members: dict[str, UsageAggregateSerializer] = SerializerField(
        read_only=True, help_text="Per-member usage, keyed by user id."
    )


class PlanStateSerializer(Serializer):
    """``GET /orgs/{slug}/plan`` — the plan the organization acts under."""

    org_id: int = SerializerField(read_only=True)
    plan: str = SerializerField(read_only=True)
    seats: int = SerializerField(read_only=True)
    entitlements: list[str] = SerializerField(read_only=True)
    rate_tier: str = SerializerField(read_only=True)
    seats_used: int = SerializerField(
        read_only=True,
        help_text="Active members occupying a seat — only holders of seat_roles "
        "when the plan declares them.",
    )
    seat_roles: list[str] | None = SerializerField(
        read_only=True,
        help_text="The roles that take a seat; null when every member does.",
    )
    seat_available: bool = SerializerField(read_only=True)
    state: str | None = SerializerField(
        read_only=True,
        help_text="The holding period's state (active, trialing, past_due); "
        "null when no period holds and the default plan applies.",
    )
    valid_until: str | None = SerializerField(
        read_only=True,
        help_text="When the holding period ends — a trial's end; null when it "
        "holds until replaced, or none holds.",
    )


class SubscriptionStateSerializer(Serializer):
    """``PUT /orgs/{slug}/plan`` — the subscription period the change opened."""

    org_id: int = SerializerField(read_only=True)
    plan: str = SerializerField(read_only=True)
    state: str = SerializerField(read_only=True)
    seats: int = SerializerField(read_only=True)
    valid_from: str = SerializerField(read_only=True)
    valid_until: str | None = SerializerField(
        read_only=True,
        help_text="When this period stops holding; null while it holds until "
        "replaced. A trial's end.",
    )


def subscription_state(org_id: int, period: SubscriptionPeriod) -> dict[str, JSONValue]:
    """One subscription period as :class:`SubscriptionStateSerializer` renders
    it — ``PUT /orgs/{slug}/plan``'s answer, and the ``subscription`` of an
    operator's organization row (``hyper orgs list/show --json``)."""
    return SubscriptionStateSerializer(
        obj={
            "org_id": org_id,
            "plan": period.plan,
            "state": period.state.value,
            "seats": period.seats,
            "valid_from": format_datetime(period.valid_from),
            "valid_until": _moment(period.valid_until),
        }
    ).data


# ── The operator's reads (``hyper orgs --json``) ─────────────────────────


class OrgOperatorSerializer(OrganizationSerializer):
    """One organization as an operator reads it (``hyper orgs list`` and
    ``show``): the API's organization (:class:`OrganizationSerializer`, every
    field of ``GET /orgs/{slug}``), plus what a console needs that a member's
    route does not carry — where it stands in service, how many active members
    it holds, and the subscription period holding now in ``PUT
    /orgs/{slug}/plan``'s shape (null when none holds and the default plan
    applies). Absent is null, never ``""``."""

    state: str = SerializerField(
        read_only=True,
        help_text="active, or the status holding it out of service "
        "(deactivated, suspended, pending_deletion).",
    )
    active_members: int = SerializerField(read_only=True)
    subscription: dict[str, JSONValue] | None = SerializerField(
        read_only=True,
        help_text="The holding period as SubscriptionStateSerializer renders "
        "it; null when none holds.",
    )

    def get_subscription(self, obj) -> dict[str, JSONValue] | None:
        period: SubscriptionPeriod | None = obj.subscription
        return None if period is None else subscription_state(obj.id, period)


class OrgOperatorListSerializer(Serializer):
    """``hyper orgs list --json`` — one keyset page of every organization."""

    results: list[OrgOperatorSerializer] = SerializerField(read_only=True)
    next_cursor: str | None = SerializerField(
        read_only=True,
        help_text="Pass as --cursor for the next page; null on the last.",
    )


class OrgOperatorDetailSerializer(RosterPageSerializer):
    """``hyper orgs show --json`` — the roster page ``GET /orgs/{slug}/members``
    answers (:class:`RosterPageSerializer`, addresses shown: the operator may
    see them), with the organization and how many memberships it holds."""

    organization: OrgOperatorSerializer = SerializerField(read_only=True)
    members_total: int = SerializerField(read_only=True)


__all__ = [
    "AuditEntrySerializer",
    "AuditPageSerializer",
    "APIKeyCreateRequest",
    "APIKeyCreatedSerializer",
    "APIKeyListSerializer",
    "APIKeyRotateRequest",
    "APIKeyRotatedSerializer",
    "APIKeySerializer",
    "DeletionScheduleSerializer",
    "InviteAcceptRequest",
    "LifecycleEventSerializer",
    "LifecycleReasonRequest",
    "MemberStateSerializer",
    "OrgLifecycleSerializer",
    "EmailListField",
    "InviteListSerializer",
    "InviteManyRequest",
    "InviteManySerializer",
    "InviteOutcomeSerializer",
    "InvitePreviewRequest",
    "InvitePreviewSerializer",
    "InviteRequest",
    "InviteSerializer",
    "MemberAddRequest",
    "MemberRolesRequest",
    "MemberRolesSerializer",
    "MembershipSerializer",
    "OrgCreateRequest",
    "OrgRenameRequest",
    "OrgLeaveSerializer",
    "OrgListSerializer",
    "OrgOperatorDetailSerializer",
    "OrgOperatorListSerializer",
    "OrgOperatorSerializer",
    "OrgMembershipEntrySerializer",
    "OrgPublicProfileSerializer",
    "OrgSettingsSerializer",
    "OrgSwitchSerializer",
    "OrganizationSerializer",
    "PendingInviteSerializer",
    "PlanSetRequest",
    "PermissionListField",
    "PlanStateSerializer",
    "RoleCatalogSerializer",
    "RoleCreateRequest",
    "RoleSerializer",
    "RoleUpdateRequest",
    "RosterEntrySerializer",
    "RosterPageSerializer",
    "RoleListField",
    "SettingsPatchField",
    "SettingsPatchRequest",
    "SubscriptionStateSerializer",
    "TransferRequest",
    "UsageAggregateSerializer",
    "UsageReportSerializer",
    "VALIDATION_DETAIL",
    "invite_state",
    "subscription_state",
]
