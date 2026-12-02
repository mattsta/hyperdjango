"""JSON API for organizations — the mountable router over :class:`OrgService`.

Every write goes through the service, which is the single membership write
authority; nothing here touches ``hyper_memberships``, role grants, invites or
subscriptions directly. The router's own job is exactly three things: resolve
the organization named in the path, refuse a path that disagrees with the
organization the request is scoped to, and shape the result as JSON.

**The slug/tenant rule.** Every organization-scoped handler resolves the slug
AND requires that it names the organization the request already resolved to
(:func:`~hyperdjango.orgs.context.current_org`). A slug the caller belongs to
but did not claim is a ``403`` telling them to claim it (the selection header,
or a switch); a slug they do not belong to — existing or not — is a ``404``,
which leaks nothing about organizations they cannot see. The path is never
allowed to silently re-scope the request: that is how a write lands in the
wrong organization while every guard still passes.

Mounted by :func:`~hyperdjango.orgs.install_organizations`, the slug IS the
request's claim: the installer declares the router's ``/orgs/`` prefix a
claim path (``OrgPolicy.claim_paths``), so the resolver scopes
``/orgs/acme/...`` to ``acme`` when the caller belongs to it — no selection
header needed — and to no organization when they do not, which this router
then answers with the same 404. A header, when one is sent, still wins, and a
slug disagreeing with it is the 403 below.

``POST /orgs/{slug}/switch`` is the one deliberate exemption, because switching
INTO an organization necessarily names one that is not the active one. It
verifies membership instead, through the service, and re-issues the session
cookie with the rebuilt session rather than mutating the live one.

**Sessions are issued to people.** Every route that issues or rebuilds a
session — switch, create, accept, leave, transfer — declares
``Require.session()``, which refuses a request that presented an API key. A
key is an integration credential bounded to one organization and its scopes;
the session it would buy is its creator's whole identity, in every
organization they belong to, surviving the key's revocation.

Routes whose dependency is absent are not registered at all: no
``api_key_model`` means no ``/keys`` routes, no ``engine`` means no ``/usage``
route, and no ``PlanRegistry`` on the service means no ``/plan`` routes. A
route that could only ever answer "not configured" is worse than a 404 — it
shows up in the OpenAPI document as if it worked.

Errors are raised, not encoded: ``OrgPolicyError`` (409),
``OrgAuthorizationError`` (403) and their subclasses are registered with the
exception layer, so a service refusal becomes an accurate status on both
dispatch paths without a single try/except here.

**Every body is a serializer.** Request and response shapes live in
:mod:`hyperdjango.orgs.serializers` and are bound to the handlers with
``@api_input``/``@api_output``, so the OpenAPI document describes the fields
rather than saying ``{"type": "object"}``, and a body that violates the shape
is refused once with a per-field ``errors`` map.

**One answer for an unavailable slug.** ``POST /orgs/`` never says WHICH kind
of unavailable a slug is. A slug that is already taken and a slug that cannot
be canonicalized get the identical refusal, so the route cannot be walked to
learn which organizations exist. Everything that depends on server-side state
is decided by the service, which authorizes before it looks anything up; the
only refusals this handler makes on its own are about the caller's own input.

Usage:
    from hyperdjango.orgs.routes import orgs_router

    router = orgs_router(service, api_key_model=OrgAPIKey, engine=meter_engine)
    app.router.include("", router)
"""

from datetime import UTC, datetime, timedelta

from hyperdjango.auth.sessions import (
    SessionAuth,
    build_session_data,
    carry_forward_session,
)
from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.exceptions import HTTPException
from hyperdjango.guard import Require, guard
from hyperdjango.limits import (
    bounded_int,
    bounded_len,
    max_in_list,
    max_limit,
    max_search_len,
)
from hyperdjango.metering import BucketSize, period_window
from hyperdjango.native import fast_json_dumps
from hyperdjango.openapi import api_input, api_output
from hyperdjango.orgs.api_keys import OrgAPIKeyMixin
from hyperdjango.orgs.context import current_org, current_principal
from hyperdjango.orgs.export import ExportChunk
from hyperdjango.orgs.guard import (
    ORG_SCOPE_AUDIT,
    ORG_SCOPE_BILLING,
    ORG_SCOPE_KEYS,
    ORG_SCOPE_MEMBERS,
    ORG_SCOPE_READ,
    ORG_SCOPE_SETTINGS,
    register_org_requirements,
)
from hyperdjango.orgs.lifecycle import in_service
from hyperdjango.orgs.metering import member_usage_breakdown, org_usage
from hyperdjango.orgs.models import (
    ORG_BLOB_COLUMNS,
    MembershipState,
    Organization,
    OrgInvite,
)
from hyperdjango.orgs.plans import current_plan, current_subscription
from hyperdjango.orgs.policy import MembershipMode, OrgPolicyError
from hyperdjango.orgs.principal import ServiceActor
from hyperdjango.orgs.roles import PERM_MEMBER_ADD
from hyperdjango.orgs.serializers import (
    VALIDATION_DETAIL,
    AccountInviteListSerializer,
    APIKeyCreatedSerializer,
    APIKeyCreateRequest,
    APIKeyListSerializer,
    APIKeyRotatedSerializer,
    APIKeyRotateRequest,
    APIKeySerializer,
    AuditEntrySerializer,
    AuditPageSerializer,
    DeletionScheduleSerializer,
    InviteAcceptRequest,
    InviteListSerializer,
    InviteManyRequest,
    InviteManySerializer,
    InviteOutcomeSerializer,
    InvitePreviewRequest,
    InvitePreviewSerializer,
    InviteRequest,
    InviteSerializer,
    LifecycleEventSerializer,
    LifecycleReasonRequest,
    MemberAddRequest,
    MemberRolesRequest,
    MemberRolesSerializer,
    MembershipSerializer,
    MemberStateSerializer,
    OrganizationSerializer,
    OrgCreateRequest,
    OrgLeaveSerializer,
    OrgLifecycleSerializer,
    OrgListSerializer,
    OrgMembershipEntrySerializer,
    OrgRenameRequest,
    OrgSettingsSerializer,
    OrgSwitchSerializer,
    PendingInviteSerializer,
    PlanSetRequest,
    PlanStateSerializer,
    RoleCatalogSerializer,
    RoleCreateRequest,
    RoleSerializer,
    RoleUpdateRequest,
    RosterEntrySerializer,
    RosterPageSerializer,
    SettingsPatchRequest,
    SubscriptionStateSerializer,
    TransferRequest,
    UsageAggregateSerializer,
    UsageReportSerializer,
    subscription_state,
)
from hyperdjango.orgs.service import (
    DEFAULT_LIST_PAGE,
    OrgAuthorizationError,
    OrgService,
    OrgValidationError,
    resolve_alias,
)
from hyperdjango.response import (
    MappedStream,
    Response,
    content_disposition_attachment,
)
from hyperdjango.router import Router
from hyperdjango.serializers import read_serializer_body
from hyperdjango.validation.core.coercion import format_datetime, parse_datetime

# The smallest step a datetime takes: an exclusive ``end`` minus this is the
# last instant the window includes.
_ONE_TICK = timedelta(microseconds=1)

# The rollup buckets the metering layer aggregates into — the only values a
# usage query's ``period`` may name.
_BUCKET_PERIODS = frozenset(size.value for size in BucketSize)

# The roles a new member gets when the caller names none.
_DEFAULT_ROLES = ["member"]

# The ONE thing ``POST /orgs/`` says about a slug the caller cannot have. It
# does not name the slug and does not say whether the slug is taken or simply
# unusable: a caller who can tell those apart can walk the route to enumerate
# the organizations that exist, including ones they cannot see.
_SLUG_UNAVAILABLE = "That organization slug is not available."


def _export_line(chunk: ExportChunk) -> bytes:
    """One NDJSON line of an organization export: ``{"model", "rows"}``."""
    return fast_json_dumps({"model": chunk.model, "rows": list(chunk.rows)}) + b"\n"


# ── Request helpers ──────────────────────────────────────────────────────


_TRUE_QUERY_VALUES = frozenset({"1", "true", "yes", "on"})


def _flag(request, key: str) -> bool:
    """One boolean query parameter, absent meaning False.

    A bare ``?include_inactive`` (no value) reads as True, which is what a
    hand-typed URL means by it.
    """
    raw = request.query(key)
    if raw is None:
        return False
    return raw == "" or raw.strip().lower() in _TRUE_QUERY_VALUES


def _page_query(request) -> tuple[int, str | None]:
    """A listing's ``?limit=`` and its ``?cursor=``.

    The limit bounded to the service's page ceiling before it is a number;
    the cursor is the previous page's opaque ``next_cursor``, verified by
    :func:`hyperdjango.keyset.keyset_page` against the listing and the
    organization it was minted for (one that does not verify is the 400,
    never the first page).
    """
    raw_limit = request.query("limit")
    limit = (
        DEFAULT_LIST_PAGE
        if raw_limit is None
        else bounded_int(raw_limit, name="limit", lo=1, hi=max_limit())
    )
    return limit, request.query("cursor") or None


def _requested_roles(payload: dict[str, object]) -> list[str]:
    """The roles a write body asked for, or the default set when it named none.

    An explicitly empty list means exactly that — no roles — and is not the
    same as omitting the field.

    The count is bounded before the list is copied. Every name in it becomes a
    role grant this request writes and then reads back, and the field's own
    validator only checks that each entry is a non-empty string — so a body
    naming a hundred thousand roles was a hundred thousand grants attempted
    inside one request. REQUEST_MAX_IN_LIST is the ceiling because that is what
    these names become: the right-hand side of one statement.
    """
    named = payload.get("roles")
    if named is None:
        return list(_DEFAULT_ROLES)
    bounded_len(named, name="roles", hi=max_in_list())
    return list(named)


def _require_known_plan(service: OrgService, name: str) -> None:
    """Refuse a plan name the application never declared.

    The registry raises ``LookupError`` for an unknown plan, which no layer
    maps to a status — it would leave the handler as an opaque 500 for what is
    plainly a bad field. The caller gets the field, and the names that exist.
    """
    if name not in service.registry:
        known = ", ".join(sorted(plan.name for plan in service.registry))
        raise HTTPException(
            400,
            VALIDATION_DETAIL,
            errors={
                "plan": f"Unknown plan {name!r}. Declared plans: {known or 'none'}"
            },
        )


def _member_org_ids(request) -> set[int]:
    """Every organization this request is entitled to act in.

    An API-key request acts in exactly one; a session request acts in any of
    its materialized memberships. Used only to choose between 403 and 404 on a
    slug mismatch, never to grant anything.
    """
    principal = request.api_principal
    if principal is not None:
        return {principal.org_id}
    user = request.user
    if user is None or not user.is_authenticated:
        return set()
    # bounded: the session's materialized memberships, which the session builder
    # truncates at ORG_SESSION_MAX_MEMBERSHIPS
    return {entry.id for entry in user.orgs}


def _acting_user_id(request) -> int:
    """The user id this request acts as, or a 401."""
    principal = request.api_principal
    if principal is not None and principal.user_id is not None:
        return principal.user_id
    user = request.user
    if user is None or not user.is_authenticated:
        raise HTTPException(401, "Authentication required")
    return user.id


async def _actor(service: OrgService, request) -> User | ServiceActor:
    """The actor the service authorizes against.

    For a person — a session, or a member's key acting as its creator — the
    persisted :class:`~hyperdjango.auth.user.User` row rather than the session
    projection: a session materialized before a privilege change must not be
    able to vouch for itself.

    For a service account — an organization-owned key minted with a role — a
    :class:`~hyperdjango.orgs.principal.ServiceActor` carrying that role's
    permissions as the key middleware resolved them; the route's scope check
    has already narrowed what the key may call. An organization-owned key with
    no role acts as nobody (403).
    """
    principal = request.api_principal
    if principal is not None and principal.user_id is None:
        actor = ServiceActor.from_principal(principal)
        if actor is None:
            raise HTTPException(
                403,
                "This organization key has no service role, so it acts as nobody; "
                "mint a service account with a role to act through the API.",
            )
        return actor
    user_id = _acting_user_id(request)
    row = await User.objects.using(service.db).filter(id=user_id).first()
    if row is None:
        raise HTTPException(401, "Authentication required")
    return row


async def _resolve_org(service: OrgService, request, slug: str) -> Organization:
    """The organization named by ``slug``, if it is the one this request claimed.

    See the module docstring for the rule this enforces. The membership set only
    decides which refusal is honest: 403 for "yours, but not the one you are
    acting in", 404 for everything else.
    """
    # The JSON blobs are not read by any handler that resolves the
    # organization this way — the settings routes read them through the
    # service, which checks who may see them — so they are not fetched per
    # request.
    # No lifecycle read: the request's tenant is established only for an
    # organization in service — a session materializes no other, a key of one
    # out of service is refused — so matching the tenant below is the check.
    org = await (
        Organization.objects.using(service.db)
        .defer(*ORG_BLOB_COLUMNS)
        .filter(slug=slug)
        .first()
    )
    tenant = current_org()
    if org is None:
        await _redirect_alias(service, request, slug)
    if org is None or tenant is None or tenant.tenant_id != org.id:
        if org is not None and org.id in _member_org_ids(request):
            raise HTTPException(
                403,
                f"This request is scoped to a different organization than "
                f"{slug!r}: its organization header names another, or this "
                f"router was mounted without the path as a claim. Send the "
                f"header that matches the path, or none.",
            )
        raise HTTPException(404, "Organization not found")
    return org


async def _redirect_alias(service: OrgService, request, slug: str) -> None:
    """Redirect a request naming a renamed organization's old slug.

    Reached only when no organization holds ``slug`` — the canonical path
    costs nothing. A live alias
    (:class:`~hyperdjango.orgs.models.OrgSlugAlias`) naming an organization
    this caller belongs to answers a redirect to the same path under the
    canonical slug: 301 for a read, 308 for a write, so the method and body
    are replayed there rather than turned into a GET. Anyone else gets the 404
    they would have got — the alias tells a stranger nothing, not even that
    the slug was ever used.
    """
    target = await resolve_alias(service.db, slug)
    if target is None or target.id not in _member_org_ids(request):
        return
    marker = f"/orgs/{slug}"
    path = request.path
    at = path.find(marker)
    if at < 0:
        return
    # bounded: the request path is part of the request head, and the native
    # server refuses a head that does not fit its 8 KiB connection buffer with
    # 431 before any of it becomes a Python string
    tail = path[at + len(marker) :]
    if tail and not tail.startswith("/"):
        return
    # bounded: the prefix of that same path, and a slug of at most
    # ORG_SLUG_MAX_LENGTH characters read back from the organization's row
    location = f"{path[:at]}/orgs/{target.slug}{tail}"
    if request.query_string:
        location = f"{location}?{request.query_string}"
    status = 301 if request.method in ("GET", "HEAD") else 308
    raise HTTPException(status, "Organization moved", headers={"location": location})


def _session_auth(request) -> SessionAuth:
    """The application's :class:`SessionAuth`, for re-issuing a session cookie.

    Discovered from the running application's middleware stack rather than
    required as an argument, so mounting the router stays a one-liner. An
    application that installed organizations without a session layer cannot
    switch at all, which is a configuration error, not a runtime 500.
    """
    app = request.app
    if app is not None:
        for middleware in app._middleware._middleware or ():
            if isinstance(middleware, SessionAuth):
                return middleware
    raise HTTPException(
        503, "Organization switching requires SessionAuth on the application"
    )


def _carried_extra(request) -> dict[str, object]:
    """The caller's current session minus everything a rebuild re-derives.

    A rebuild is the only safe way to change authorization state, but the
    session holds more than authorization state: an application's own identity
    fields, a role label, flash messages, a cart. Rebuilding from ``(id,
    username)`` alone silently dropped all of it on every create-organization,
    accept-invitation, switch and ownership transfer. These keys are handed
    back to ``build_session_data`` so the rebuild replaces what it recomputes
    and preserves everything else.
    """
    user = request.user
    extra = carry_forward_session(dict(request.session))
    extra["username"] = user.username
    return extra


async def _refresh_session(service: OrgService, request, response) -> None:
    """Re-issue the caller's session after a change to their OWN memberships.

    Creating an organization, accepting an invitation and transferring
    ownership all change the caller's own membership or roles, so the service
    invalidates their live sessions (a session materializes membership at login
    and must never carry a stale set). The same response therefore carries a
    freshly built session cookie, exactly as the switch route does, so the
    caller stays signed in and their next request already sees the change. The
    session is rebuilt, never mutated.

    A request authenticated by an API key has no session to re-issue and holds
    no membership state to go stale; there is nothing to do for it.

    Returns the session it built, so a handler can answer with what the caller
    now holds instead of making them ask again — None when there was none to
    re-issue.
    """
    user = request.user
    if request.api_principal is not None or user is None or not user.is_authenticated:
        return None
    session = await build_session_data(
        user.id, service.db, id=user.id, **_carried_extra(request)
    )
    await _session_auth(request).login_async(response, session, request)
    return session


def _window(request) -> tuple[str, datetime, datetime]:
    """The reporting period and window for a usage query.

    ``period`` names one of the metering layer's rollup buckets. An unknown one
    is a 400 naming the valid values: passed through it would silently match no
    aggregate row at all and report zero usage, which reads as "nothing
    happened" rather than "you asked the wrong question".

    With no ``start`` the window is the period the report is about: the
    billing period (:func:`~hyperdjango.metering.period_window`) holding at
    ``end``, or now, so the route answers over the same bucket a quota and
    ``usage_report`` do. A trailing count of days straddles a period boundary
    and puts last period's tail into this period's figure.
    """
    period = request.query("period") or BucketSize.MONTHLY.value
    if period not in _BUCKET_PERIODS:
        raise HTTPException(
            400,
            f"'period' must be one of {', '.join(sorted(_BUCKET_PERIODS))}, "
            f"got {period!r}",
        )
    named_end = _moment(request.query("end"))
    start = _moment(request.query("start"))
    if start is None:
        if named_end is None:
            window = period_window(period)
            start, end = window.start, window.end
        else:
            # ``end`` is exclusive: the period is the one holding at the last
            # instant before it, so an end on a boundary reports the period
            # that boundary closes rather than an empty one it opens.
            start = period_window(period, named_end - _ONE_TICK).start
            end = named_end
    else:
        end = utc_now() if named_end is None else named_end
    if start >= end:
        raise HTTPException(400, "'start' must be before 'end'")
    return period, start, end


def _moment(raw: str | None) -> datetime | None:
    """One ISO-8601 query parameter as an aware datetime (UTC when it names
    no offset). An RFC 9557 zone suffix is read back as that ZoneInfo zone,
    and a suffix the offset does not match is refused like any bad text."""
    if not raw:
        return None
    try:
        parsed = parse_datetime(raw)
    except ValueError:
        raise HTTPException(400, f"{raw!r} is not an ISO-8601 timestamp") from None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


_MEMBER_STATES = frozendict({state.value: state for state in MembershipState})


def _roster_query(request) -> tuple[MembershipState | None, str | None, str | None]:
    """The roster's ``?state=``, ``?role=`` and ``?q=``, each bounded or
    refused naming the parameter."""
    raw_state = request.query("state")
    state = None
    if raw_state:
        state = _MEMBER_STATES.get(raw_state)
        if state is None:
            raise HTTPException(
                400,
                VALIDATION_DETAIL,
                errors={"state": f"one of {', '.join(sorted(_MEMBER_STATES))}"},
            )
    search = request.query("q") or None
    if search is not None and len(search) > max_search_len():
        raise HTTPException(
            400,
            VALIDATION_DETAIL,
            errors={"q": f"at most {max_search_len()} characters"},
        )
    return state, request.query("role") or None, search


def _may_see_addresses(request) -> bool:
    """Whether this caller is shown members' email addresses and may search
    by them: whoever may add members — who sees the addresses invitations go
    to already — or a site superuser. Everybody else sees names only. From
    the principal the request already carries: no database work."""
    user = request.user
    if request.api_principal is None and user is not None and user.is_superuser:
        return True
    principal = current_principal(request)
    return principal is not None and principal.has_org_perm(PERM_MEMBER_ADD)


def _member_add_requirements(service: OrgService) -> tuple[object, ...]:
    """The guard chain for the route that grows a team.

    ``Require.seat_available()`` is added only when the application declared
    plans. Without a registry the requirement cannot be evaluated at all — it
    raises rather than guessing, since answering "allowed" with no plans
    configured would turn a missing configuration into an open door — so an
    unplanned application gets the membership requirement alone, which is
    exactly the enforcement it asked for.
    """
    scoped = (Require.org_member(), Require.org_scope(ORG_SCOPE_MEMBERS))
    if service.registry is None:
        return scoped
    return (*scoped, Require.seat_available())


# ── Router ───────────────────────────────────────────────────────────────


def orgs_router(
    service: OrgService,
    *,
    api_key_model: type[OrgAPIKeyMixin] | None = None,
    engine=None,
) -> Router:
    """Build the organization JSON API over ``service``.

    Args:
        service: The membership write authority every mutation routes through.
        api_key_model: The application's concrete ``OrgAPIKeyMixin`` model.
            Without it the ``/keys`` routes are not registered. Give the SAME
            model to the service: minting goes through
            ``OrgService.create_api_key``, which refuses a service that was
            built without one.
        engine: A ``MeterEngine``. Without it the ``/usage`` route is not
            registered.

    Returns:
        A :class:`~hyperdjango.router.Router` with absolute patterns
        (``/orgs/...``, ``/invites/accept``). Mount it with
        ``app.router.include("", router)``, or under a prefix of your own.
    """
    register_org_requirements()
    router = Router()

    # ── Organizations ────────────────────────────────────────────────────

    @router.get("/orgs/", name="orgs_list")
    @guard(Require.authenticated(), Require.org_scope(ORG_SCOPE_READ))
    @api_output(OrgListSerializer)
    async def list_orgs(request):
        """List my organizations.

        Read straight from the session's materialized membership set, so it
        costs no database work and can never disagree with what the resolver
        and the guards will accept.

        ``orgs_total`` says how many memberships there are. It differs from the
        length of ``orgs`` only when the session cap
        (``ORG_SESSION_MAX_MEMBERSHIPS``) truncated the list, which the list
        itself cannot say — a caller rendering a switcher needs to know it is
        showing a page of a longer set.
        """
        active = current_org()
        # bounded: the session's materialized memberships, truncated at
        # ORG_SESSION_MAX_MEMBERSHIPS — which is why orgs_total is reported
        # separately below
        entries = [entry.to_session() for entry in request.user.orgs]
        total = request.session.get("orgs_total", len(entries))
        return OrgListSerializer(
            obj={
                "orgs": OrgMembershipEntrySerializer(obj=entries, many=True).data,
                "active_org_id": None if active is None else active.tenant_id,
                "orgs_total": total,
            }
        ).data

    @router.post("/orgs/", name="orgs_create")
    @guard(Require.session())
    @api_input(OrgCreateRequest)
    @api_output(OrganizationSerializer)
    async def create_org(request):
        """Create an organization.

        Whether the caller may create one at all is the policy's decision and
        the service's check, not this handler's. Nothing here looks an
        organization up: the service authorizes before it looks anything up, so
        a caller who may not create one is refused identically whatever slug
        they named, and the only refusals this handler makes on its own are
        about the caller's own input.

        A slug the caller cannot have is refused with ONE answer that does not
        say whether it is taken or unusable. Telling those apart turns this
        route into a directory of every organization that exists, including the
        ones the caller may not see. The membership-cap refusal is NOT folded
        in: it is the same answer for every slug, so it discloses nothing, and
        it is the reason the caller actually needs.
        """
        payload = await read_serializer_body(request, OrgCreateRequest)
        plan = payload.get("plan")
        if plan is not None and service.registry is not None:
            _require_known_plan(service, plan)
        actor = await _actor(service, request)
        try:
            org = await service.create_org(
                actor,
                payload["slug"],
                payload["name"],
                plan=plan,
            )
        except OrgAuthorizationError:
            # Not authorized to create at all — the same answer for every slug,
            # and the one the caller needs. It discloses nothing by itself.
            raise
        except OrgValidationError as exc:
            # A name with a control character is said precisely. A slug the
            # caller cannot have gets the one answer every refused slug gets,
            # so taken and unusable stay indistinguishable.
            message = _SLUG_UNAVAILABLE if exc.field == "slug" else exc.message
            raise HTTPException(
                400, VALIDATION_DETAIL, errors={exc.field: message}
            ) from None
        except OrgPolicyError:
            # The service checks the membership cap BEFORE it looks at the slug,
            # so a capped caller was refused for that, not for the slug, and is
            # told so — that refusal is likewise identical for every slug.
            # Everything else create_org refuses here is about the slug, and
            # every slug it refuses gets the one indistinguishable answer.
            if service.policy.membership is MembershipMode.SINGLE and _member_org_ids(
                request
            ):
                raise
            raise HTTPException(
                400, VALIDATION_DETAIL, errors={"slug": _SLUG_UNAVAILABLE}
            ) from None
        response = Response.json(
            OrganizationSerializer(obj=org).data,
            status=201,
        )
        await _refresh_session(service, request, response)
        return response

    @router.get("/orgs/{slug}", name="orgs_detail")
    @guard(Require.org_member(), Require.org_scope(ORG_SCOPE_READ))
    @api_output(OrganizationSerializer)
    async def get_org(request, slug: str):
        """Get one organization."""
        org = await _resolve_org(service, request, slug)
        return OrganizationSerializer(obj=org).data

    @router.patch("/orgs/{slug}", name="orgs_rename")
    @guard(Require.org_member(), Require.org_scope(ORG_SCOPE_SETTINGS))
    @api_input(OrgRenameRequest)
    @api_output(OrganizationSerializer)
    async def rename_org(request, slug: str):
        """Rename the organization — its name, its slug, or both.

        The old slug keeps redirecting the organization's members for a year.
        The caller's session carries the slug, so this response re-issues it.
        """
        org = await _resolve_org(service, request, slug)
        payload = await read_serializer_body(request, OrgRenameRequest)
        actor = await _actor(service, request)
        record = await service.rename(
            actor,
            org,
            name=payload["name"],
            slug=payload["slug"],
            reason=payload["reason"],
        )
        response = Response.json(OrganizationSerializer(obj=record).data)
        await _refresh_session(service, request, response)
        return response

    @router.post("/orgs/{slug}/switch", name="orgs_switch")
    @guard(Require.session())
    @api_output(OrgSwitchSerializer)
    async def switch_org(request, slug: str):
        """Switch the active organization.

        The one handler exempt from the slug/tenant rule, since switching names
        an organization that is by definition not the active one. The session is
        REBUILT by the service and re-issued as a fresh cookie through the login
        path — never mutated in place, so the active organization and the roles
        and permissions materialized under it cannot disagree.
        """
        org = await (
            Organization.objects.using(service.db)
            .defer(*ORG_BLOB_COLUMNS)
            .filter(slug=slug)
            .first()
        )
        if org is None or not await in_service(service.db, org.id):
            raise HTTPException(404, "Organization not found")
        user = request.user
        session = await service.switch(
            user.id, org.id, id=user.id, **_carried_extra(request)
        )
        response = Response.json(
            OrgSwitchSerializer(
                obj={
                    "active_org_id": session["active_org_id"],
                    "org": org,
                    "org_roles": session["org_roles"],
                }
            ).data
        )
        await _session_auth(request).login_async(response, session, request)
        return response

    @router.patch("/orgs/{slug}/settings", name="orgs_settings")
    @guard(Require.org_member(), Require.org_scope(ORG_SCOPE_SETTINGS))
    @api_input(SettingsPatchRequest)
    @api_output(OrgSettingsSerializer)
    async def update_settings(request, slug: str):
        """Merge keys into the organization's settings.

        A shallow merge, so one caller writing its own key never erases
        another's, and a key sent as ``null`` is REMOVED rather than stored as
        null — which is how a setting goes back to its default without a second
        verb. Requires ``organization.change``, the permission that renames it.

        The keys are the application's: the framework declares none and reads
        none. This exists so per-organization configuration can live next to
        the organization without an application writing the framework's table
        behind the write authority's back.
        """
        org = await _resolve_org(service, request, slug)
        payload = await read_serializer_body(request, SettingsPatchRequest)
        actor = await _actor(service, request)
        record = await service.update_settings(
            actor,
            org,
            payload.get("settings"),
            public_metadata=payload.get("public_metadata"),
        )
        return OrgSettingsSerializer(obj=record).data

    @router.get("/orgs/{slug}/settings", name="orgs_settings_get")
    @guard(Require.org_member(), Require.org_scope(ORG_SCOPE_SETTINGS))
    @api_output(OrgSettingsSerializer)
    async def get_settings(request, slug: str):
        """Read the organization's settings and public metadata.

        A member holding ``organization.view`` — every seeded role — reads
        both maps. ``settings`` is private to the members; ``public_metadata``
        is what the application may show anyone (``OrgService.public_profile``
        is its public read). A key reads them only with the ``orgs.settings``
        scope: configuration is not something a read-only dashboard key needs.
        """
        org = await _resolve_org(service, request, slug)
        actor = await _actor(service, request)
        record = await service.organization_settings(actor, org)
        return OrgSettingsSerializer(obj=record).data

    # ── Members ──────────────────────────────────────────────────────────

    @router.get("/orgs/{slug}/members", name="orgs_members_list")
    @guard(Require.org_member(), Require.org_scope(ORG_SCOPE_READ))
    @api_output(RosterPageSerializer)
    async def list_members(request, slug: str):
        """List organization members, with who they are and what they hold.

        One keyset page ordered by user id: ``?cursor=`` continues from
        ``next_cursor``, ``?limit=`` sizes it. ``?state=active|suspended`` and
        ``?role=<name>`` filter it; ``?q=`` matches a username prefix — or an
        email prefix, for a caller who may add members, who is also the only
        caller shown members' addresses. The same handful of statements
        whatever the organization's size: the page, its accounts, its roles.
        """
        org = await _resolve_org(service, request, slug)
        state, role, search = _roster_query(request)
        limit, cursor = _page_query(request)
        # bounded: limit is _page_query's bounded_int, 1..REQUEST_MAX_LIMIT
        page = await service.roster(
            org,
            state=state,
            role=role,
            search=search,
            cursor=cursor,
            limit=limit,
            with_email=_may_see_addresses(request),
        )
        return RosterPageSerializer(
            obj={
                "org_id": org.id,
                "results": RosterEntrySerializer(obj=page.items, many=True).data,
                "next_cursor": page.next_cursor,
            }
        ).data

    @router.post("/orgs/{slug}/members", name="orgs_members_add")
    @guard(*_member_add_requirements(service))
    @api_input(MemberAddRequest)
    @api_output(MembershipSerializer)
    async def add_member(request, slug: str):
        """Add a member to the organization.

        The seat limit is checked twice, on purpose. Here on the guard path,
        when the application declared plans, so a full organization is refused
        before the handler runs and the refusal is counted in
        ``hyperdjango_guard_denials_total`` and written to the security log
        like every other denial. And again inside the service, in the same
        transaction as the membership write, which is what actually makes the
        limit true under two concurrent adds — the service takes the
        organization's row lock before it counts.

        Adding somebody who is not a member asks for their consent: the answer
        is ``202 Accepted`` with the invitation bound to their account, which
        they accept with ``POST /invites/{id}/accept``. ``201`` with the
        membership is the direct add a superuser, an ``organization.operate``
        account or a ``direct_add`` policy performs.
        """
        org = await _resolve_org(service, request, slug)
        payload = await read_serializer_body(request, MemberAddRequest)
        user_id = payload["user_id"]
        actor = await _actor(service, request)
        result = await service.add_member(
            actor, org, user_id, roles=_requested_roles(payload)
        )
        if isinstance(result, OrgInvite):
            return Response.json(
                PendingInviteSerializer(
                    obj=result,
                    context={"roles": await service.invite_role_names([result])},
                ).data,
                status=202,
            )
        roles = await service.member_roles(org, [user_id])
        return Response.json(
            MembershipSerializer(obj=result, context={"roles": roles}).data,
            status=201,
        )

    @router.delete("/orgs/{slug}/members/{user_id:int}", name="orgs_members_remove")
    @guard(Require.org_member(), Require.org_scope(ORG_SCOPE_MEMBERS))
    async def remove_member(request, slug: str, user_id: int):
        """Remove a member from the organization."""
        org = await _resolve_org(service, request, slug)
        actor = await _actor(service, request)
        await service.remove_member(actor, org, user_id)
        return Response(status=204)

    @router.post(
        "/orgs/{slug}/members/{user_id:int}/suspend", name="orgs_members_suspend"
    )
    @guard(Require.org_member(), Require.org_scope(ORG_SCOPE_MEMBERS))
    @api_input(LifecycleReasonRequest)
    @api_output(MemberStateSerializer)
    async def suspend_member(request, slug: str, user_id: int):
        """Suspend a member — kept, granting nothing — recording why."""
        org = await _resolve_org(service, request, slug)
        payload = await read_serializer_body(request, LifecycleReasonRequest)
        actor = await _actor(service, request)
        membership = await service.suspend_member(
            actor, org, user_id, reason=payload["reason"]
        )
        return MemberStateSerializer(
            obj={
                "org_id": org.id,
                "user_id": user_id,
                "state": membership.state.value,
            }
        ).data

    @router.post(
        "/orgs/{slug}/members/{user_id:int}/unsuspend",
        name="orgs_members_unsuspend",
    )
    @guard(Require.org_member(), Require.org_scope(ORG_SCOPE_MEMBERS))
    @api_input(LifecycleReasonRequest)
    @api_output(MemberStateSerializer)
    async def unsuspend_member(request, slug: str, user_id: int):
        """Return a suspended member to active (takes a seat), recording why."""
        org = await _resolve_org(service, request, slug)
        payload = await read_serializer_body(request, LifecycleReasonRequest)
        actor = await _actor(service, request)
        membership = await service.unsuspend_member(
            actor, org, user_id, reason=payload["reason"]
        )
        return MemberStateSerializer(
            obj={
                "org_id": org.id,
                "user_id": user_id,
                "state": membership.state.value,
            }
        ).data

    @router.post("/orgs/{slug}/leave", name="orgs_leave")
    @guard(Require.session(), Require.org_member())
    @api_output(OrgLeaveSerializer)
    async def leave_org(request, slug: str):
        """Leave the organization.

        Separate from ``DELETE /members/{user_id}`` because it is a different
        act with a different authorization: removing somebody needs
        ``membership.remove``, which an ordinary member does not hold, and
        ending your own membership needs nothing but the membership. Without
        this route the only way out of an organization ran through whoever had
        authority over the person who wanted out.

        The service invalidates the caller's sessions — their memberships just
        changed — so the response carries a rebuilt session cookie, exactly as
        creating an organization and accepting an invitation do. Their next
        request is signed in, with the organization gone from their set.

        It answers with what they hold NOW rather than an empty 204, because
        the question a client has the instant somebody leaves is where to send
        them — and the rebuilt session already knows.
        """
        org = await _resolve_org(service, request, slug)
        actor = await _actor(service, request)
        await service.leave(actor, org)
        # The cookie is set on the response, and the body describes the session
        # that cookie now carries — so the response is built first and filled in
        # once the rebuild has happened.
        response = Response.json({})
        session = await _refresh_session(service, request, response)
        response.body = fast_json_dumps(
            OrgLeaveSerializer(
                obj={
                    "left_org_id": org.id,
                    "left_slug": org.slug,
                    "active_org_id": (
                        None if session is None else session["active_org_id"]
                    ),
                    "orgs": OrgMembershipEntrySerializer(
                        obj=[] if session is None else session["orgs"], many=True
                    ).data,
                }
            ).data
        )
        return response

    @router.patch("/orgs/{slug}/members/{user_id:int}/roles", name="orgs_members_roles")
    @guard(Require.org_member(), Require.org_scope(ORG_SCOPE_MEMBERS))
    @api_input(MemberRolesRequest)
    @api_output(MemberRolesSerializer)
    async def set_member_roles(request, slug: str, user_id: int):
        """Replace a member's roles."""
        org = await _resolve_org(service, request, slug)
        payload = await read_serializer_body(request, MemberRolesRequest)
        actor = await _actor(service, request)
        # The body's role list is bounded before it is copied, by the same
        # helper every other write body's roles go through.
        roles = await service.set_roles(actor, org, user_id, _requested_roles(payload))
        return MemberRolesSerializer(
            obj={"org_id": org.id, "user_id": user_id, "roles": roles}
        ).data

    # ── Invitations ──────────────────────────────────────────────────────

    @router.post("/orgs/{slug}/invites", name="orgs_invite")
    @guard(Require.org_member(), Require.org_scope(ORG_SCOPE_MEMBERS))
    @api_input(InviteRequest)
    @api_output(InviteSerializer)
    async def invite(request, slug: str):
        """Invite an email address to the organization.

        With an invitation delivery configured the server sends it and the
        response carries no token (``delivered: true``). Without one, the raw
        token is returned ONCE and never stored — only its hash is — so it
        must be delivered to the invitee by the caller. At most
        ``ORG_INVITES_PER_HOUR`` sends an hour per organization (429 past it).
        """
        org = await _resolve_org(service, request, slug)
        payload = await read_serializer_body(request, InviteRequest)
        actor = await _actor(service, request)
        record, raw_token = await service.invite(
            actor, org, payload["email"], roles=_requested_roles(payload)
        )
        return Response.json(
            InviteSerializer(obj=record, context={"token": raw_token}).data,
            status=201,
        )

    @router.post("/orgs/{slug}/invites/bulk", name="orgs_invite_bulk")
    @guard(Require.org_member(), Require.org_scope(ORG_SCOPE_MEMBERS))
    @api_input(InviteManyRequest)
    @api_output(InviteManySerializer)
    async def invite_many(request, slug: str):
        """Invite many addresses at once — one outcome per address.

        One transaction; each address is issued, or refused with its reason
        (malformed, already invited, no seat, over the hour's send limit),
        without affecting the others.
        """
        org = await _resolve_org(service, request, slug)
        payload = await read_serializer_body(request, InviteManyRequest)
        actor = await _actor(service, request)
        results = await service.invite_many(
            actor, org, payload["emails"], roles=_requested_roles(payload)
        )
        return InviteManySerializer(
            obj={
                "org_id": org.id,
                "results": InviteOutcomeSerializer(obj=results, many=True).data,
            }
        ).data

    @router.post("/invites/preview", name="orgs_invite_preview")
    @api_input(InvitePreviewRequest)
    @api_output(InvitePreviewSerializer)
    async def preview_invite(request):
        """What an invitation link shows before anyone signs in.

        Public: the token is the credential, and the answer — the
        organization, who invited, the role, whether it is live — reveals
        nothing its holder could not learn by accepting it. The token travels
        in the body, never the URL, so it does not land in access logs.
        """
        payload = await read_serializer_body(request, InvitePreviewRequest)
        preview = await service.preview_invite(payload["token"])
        return InvitePreviewSerializer(obj=preview).data

    @router.get("/orgs/{slug}/invites", name="orgs_invites_list")
    @guard(Require.org_member(), Require.org_scope(ORG_SCOPE_MEMBERS))
    @api_output(InviteListSerializer)
    async def list_invites(request, slug: str):
        """List the organization's invitations.

        Live ones by default — not accepted, not withdrawn, not expired.
        ``include_finished=1`` adds the ones that have ended, which is what an
        audit of a mis-sent address needs.

        No token and no hash is rendered: the raw token existed once, in the
        response that minted it, and the hash is excluded on the model itself.
        """
        org = await _resolve_org(service, request, slug)
        actor = await _actor(service, request)
        limit, cursor = _page_query(request)
        # bounded: limit is _page_query's bounded_int, 1..REQUEST_MAX_LIMIT
        page = await service.list_invites(
            actor,
            org,
            include_finished=_flag(request, "include_finished"),
            limit=limit,
            cursor=cursor,
        )
        return InviteListSerializer(
            obj={
                "org_id": org.id,
                "results": PendingInviteSerializer(
                    obj=page.items,
                    many=True,
                    context={"roles": await service.invite_role_names(page.items)},
                ).data,
                "next_cursor": page.next_cursor,
            }
        ).data

    @router.delete("/orgs/{slug}/invites/{invite_id:int}", name="orgs_invite_revoke")
    @guard(Require.org_member(), Require.org_scope(ORG_SCOPE_MEMBERS))
    async def revoke_invite(request, slug: str, invite_id: int):
        """Withdraw an invitation.

        An invitation is a bearer credential with a lifetime: sent to the wrong
        address it used to stay valid until it expired, with nothing anyone
        could do about it. The row is marked rather than deleted, so who
        invited that address and who took it back both survive the correction.
        """
        org = await _resolve_org(service, request, slug)
        actor = await _actor(service, request)
        await service.revoke_invite(actor, org, invite_id)
        return Response(status=204)

    @router.post(
        "/orgs/{slug}/invites/{invite_id:int}/resend", name="orgs_invite_resend"
    )
    @guard(Require.org_member(), Require.org_scope(ORG_SCOPE_MEMBERS))
    @api_output(InviteSerializer)
    async def resend_invite(request, slug: str, invite_id: int):
        """Issue a fresh token for a live invitation, to the same address.

        The previous token is dead the moment this returns — the row holds one
        hash and this replaces it — so a resend is also how a link that reached
        the wrong inbox is cut without withdrawing the invitation.
        """
        org = await _resolve_org(service, request, slug)
        actor = await _actor(service, request)
        record, raw_token = await service.resend_invite(actor, org, invite_id)
        return InviteSerializer(obj=record, context={"token": raw_token}).data

    @router.post("/invites/accept", name="orgs_invite_accept")
    @guard(Require.session())
    @api_input(InviteAcceptRequest)
    @api_output(MembershipSerializer)
    async def accept_invite(request):
        """Accept an invitation.

        Not organization-scoped by design: the token names the organization, and
        the accepting user is by definition not yet a member of it.
        """
        payload = await read_serializer_body(request, InviteAcceptRequest)
        actor = await _actor(service, request)
        membership = await service.accept_invite(actor, payload["token"])
        roles = await service.member_roles(membership.org_id, [membership.user_id])
        response = Response.json(
            MembershipSerializer(obj=membership, context={"roles": roles}).data,
            status=201,
        )
        await _refresh_session(service, request, response)
        return response

    @router.get("/invites/pending", name="orgs_invites_pending")
    @guard(Require.session())
    @api_output(AccountInviteListSerializer)
    async def pending_invites(request):
        """The live invitations naming the caller's account.

        What an administrator's ``POST /orgs/{slug}/members`` produced when it
        asked this user to join: each is accepted with
        ``POST /invites/{id}/accept`` or left to expire. Not organization-
        scoped — the caller is by definition not yet a member.
        """
        actor = await _actor(service, request)
        rows = await service.pending_invites_for(actor)
        return AccountInviteListSerializer(
            obj={
                "invites": PendingInviteSerializer(
                    obj=rows,
                    many=True,
                    context={"roles": await service.invite_role_names(rows)},
                ).data
            }
        ).data

    @router.post("/invites/{invite_id:int}/accept", name="orgs_invite_accept_account")
    @guard(Require.session())
    @api_output(MembershipSerializer)
    async def accept_account_invite(request, invite_id: int):
        """Accept an invitation that names the caller's account.

        No token: the invitation is bound to this account, so being signed in
        as it is the proof. The session is rebuilt on the response, exactly as
        accepting a token invitation does.
        """
        actor = await _actor(service, request)
        membership = await service.accept_account_invite(actor, invite_id)
        roles = await service.member_roles(membership.org_id, [membership.user_id])
        response = Response.json(
            MembershipSerializer(obj=membership, context={"roles": roles}).data,
            status=201,
        )
        await _refresh_session(service, request, response)
        return response

    # ── Roles ────────────────────────────────────────────────────────────

    @router.get("/orgs/{slug}/roles", name="orgs_roles_list")
    @guard(Require.org_member(), Require.org_scope(ORG_SCOPE_READ))
    @api_output(RoleCatalogSerializer)
    async def list_roles(request, slug: str):
        """The roles this organization may grant: name, rank, permissions,
        and whether the caller may confer each — what a role picker shows."""
        org = await _resolve_org(service, request, slug)
        actor = await _actor(service, request)
        roles = await service.role_catalog(actor, org)
        return RoleCatalogSerializer(
            obj={
                "org_id": org.id,
                "roles": RoleSerializer(obj=roles, many=True).data,
            }
        ).data

    @router.post("/orgs/{slug}/roles", name="orgs_roles_create")
    @guard(Require.org_member(), Require.org_scope(ORG_SCOPE_MEMBERS))
    @api_input(RoleCreateRequest)
    @api_output(RoleSerializer)
    async def create_role(request, slug: str):
        """Define a role of the organization's own — ranked strictly below the
        caller, carrying only permissions the caller holds."""
        org = await _resolve_org(service, request, slug)
        payload = await read_serializer_body(request, RoleCreateRequest)
        actor = await _actor(service, request)
        role = await service.create_role(
            actor,
            org,
            payload["name"],
            rank=payload["rank"],
            permissions=payload.get("permissions") or [],
        )
        return Response.json(RoleSerializer(obj=role).data, status=201)

    @router.patch("/orgs/{slug}/roles/{name}", name="orgs_roles_update")
    @guard(Require.org_member(), Require.org_scope(ORG_SCOPE_MEMBERS))
    @api_input(RoleUpdateRequest)
    @api_output(RoleSerializer)
    async def update_role(request, slug: str, name: str):
        """Change one of the organization's own roles."""
        org = await _resolve_org(service, request, slug)
        payload = await read_serializer_body(request, RoleUpdateRequest)
        actor = await _actor(service, request)
        role = await service.update_role(
            actor,
            org,
            name,
            rank=payload.get("rank"),
            permissions=payload.get("permissions"),
        )
        return RoleSerializer(obj=role).data

    @router.delete("/orgs/{slug}/roles/{name}", name="orgs_roles_delete")
    @guard(Require.org_member(), Require.org_scope(ORG_SCOPE_MEMBERS))
    async def delete_role(request, slug: str, name: str):
        """Delete one of the organization's own roles — refused while held."""
        org = await _resolve_org(service, request, slug)
        actor = await _actor(service, request)
        await service.delete_role(actor, org, name)
        return Response(status=204)

    # ── Audit ────────────────────────────────────────────────────────────

    @router.get("/orgs/{slug}/audit", name="orgs_audit")
    @guard(Require.org_member(), Require.org_scope(ORG_SCOPE_AUDIT))
    @api_output(AuditPageSerializer)
    async def audit(request, slug: str):
        """Read the organization's audit trail, newest first.

        Every change the write authority made inside this organization —
        memberships, roles, invitations, keys, settings, the plan and the
        subscription's state — with who made it. ``organization.audit``,
        held by owners and admins; ``?cursor=`` (a page's ``next_cursor``)
        pages to older rows.
        """
        org = await _resolve_org(service, request, slug)
        actor = await _actor(service, request)
        limit, cursor = _page_query(request)
        # bounded: limit is _page_query's bounded_int, 1..REQUEST_MAX_LIMIT
        page = await service.audit_trail(actor, org, cursor=cursor, limit=limit)
        # The service history rides the first page: the trail pages by row
        # id, and the history is a short list of its own.
        lifecycle = (
            [] if page.has_previous else await service.lifecycle_history(actor, org)
        )
        return AuditPageSerializer(
            obj={
                "org_id": org.id,
                "results": AuditEntrySerializer(obj=page.items, many=True).data,
                "lifecycle": LifecycleEventSerializer(obj=lifecycle, many=True).data,
                "next_cursor": page.next_cursor,
            }
        ).data

    # ── Lifecycle ────────────────────────────────────────────────────────

    @router.post("/orgs/{slug}/deactivate", name="orgs_deactivate")
    @guard(Require.session(), Require.org_role("owner"))
    @api_input(LifecycleReasonRequest)
    @api_output(OrgLifecycleSerializer)
    async def deactivate(request, slug: str):
        """Take the organization out of service — the owner's switch.

        Every member's session re-materializes without it on their next
        request, including the caller's: this response carries the caller's
        rebuilt session. Returning it to service is an operator's or the
        owner's act from outside it (``hyper orgs reactivate``, the admin), since
        no request can claim an organization out of service.
        """
        org = await _resolve_org(service, request, slug)
        payload = await read_serializer_body(request, LifecycleReasonRequest)
        actor = await _actor(service, request)
        await service.set_org_active(actor, org, False, reason=payload["reason"])
        response = Response.json(
            OrgLifecycleSerializer(
                obj={"org_id": org.id, "slug": org.slug, "state": "deactivated"}
            ).data
        )
        await _refresh_session(service, request, response)
        return response

    # ── Deletion and export ──────────────────────────────────────────────
    #
    # Outside the /orgs/ claim path on purpose: an organization whose deletion
    # is scheduled is out of service, so no request can claim it — and its
    # owner still has to be able to take it back or take a copy during the
    # grace. The service authorizes each one against the database (an ACTIVE
    # owner of THIS organization, or an operator), never against the session.

    async def _org_by_slug(slug: str) -> Organization:
        org = await (
            Organization.objects.using(service.db)
            .defer(*ORG_BLOB_COLUMNS)
            .filter(slug=slug)
            .first()
        )
        if org is None:
            raise HTTPException(404, "Organization not found")
        return org

    @router.post("/org-deletions/{slug}", name="orgs_deletion_schedule")
    @guard(Require.session())
    @api_input(LifecycleReasonRequest)
    @api_output(DeletionScheduleSerializer)
    async def schedule_deletion(request, slug: str):
        """Schedule the organization's deletion after the default grace.

        It leaves service now — every member's session drops it on their next
        request, the caller's in this response — and is purged when the grace
        runs out, unless the owner cancels first.
        """
        org = await _org_by_slug(slug)
        payload = await read_serializer_body(request, LifecycleReasonRequest)
        actor = await _actor(service, request)
        schedule = await service.schedule_deletion(actor, org, reason=payload["reason"])
        response = Response.json(
            DeletionScheduleSerializer(
                obj={
                    "org_id": org.id,
                    "slug": org.slug,
                    "state": "pending_deletion",
                    "purge_after": format_datetime(schedule.purge_after),
                }
            ).data
        )
        await _refresh_session(service, request, response)
        return response

    @router.post("/org-deletions/{slug}/cancel", name="orgs_deletion_cancel")
    @guard(Require.session())
    @api_input(LifecycleReasonRequest)
    @api_output(DeletionScheduleSerializer)
    async def cancel_deletion(request, slug: str):
        """Cancel the organization's scheduled deletion inside its grace."""
        org = await _org_by_slug(slug)
        payload = await read_serializer_body(request, LifecycleReasonRequest)
        actor = await _actor(service, request)
        await service.cancel_deletion(actor, org, reason=payload["reason"])
        response = Response.json(
            DeletionScheduleSerializer(
                obj={
                    "org_id": org.id,
                    "slug": org.slug,
                    "state": "active"
                    if await in_service(service.db, org.id)
                    else "suspended",
                    "purge_after": None,
                }
            ).data
        )
        await _refresh_session(service, request, response)
        return response

    @router.get("/org-exports/{slug}", name="orgs_export")
    @guard(Require.session())
    async def export(request, slug: str):
        """Everything the platform and the application hold for the
        organization, as newline-delimited JSON — one ``{"model", "rows"}``
        object per line, streamed a page at a time."""
        org = await _org_by_slug(slug)
        actor = await _actor(service, request)
        chunks = await service.export_organization(actor, org)

        # A MappedStream, never a generator over ``chunks``: closing the
        # body (the client left, the chain dropped it) closes the export.
        return Response.stream(
            MappedStream(chunks, _export_line),
            content_type="application/x-ndjson",
            headers={
                "content-disposition": content_disposition_attachment(
                    f"{org.slug}-export.ndjson"
                )
            },
        )

    # ── Ownership ────────────────────────────────────────────────────────

    @router.post("/orgs/{slug}/transfer", name="orgs_transfer")
    @guard(Require.session(), Require.org_role("owner"))
    @api_input(TransferRequest)
    @api_output(OrganizationSerializer)
    async def transfer(request, slug: str):
        """Transfer ownership to another active member.

        The transfer changes the caller's OWN roles — they stop being the
        owner — so the service invalidates their live sessions, exactly as
        creating an organization and accepting an invitation do. This response
        therefore carries a rebuilt session for them, or the administrative
        action they just took would sign them out on their next request.
        """
        org = await _resolve_org(service, request, slug)
        payload = await read_serializer_body(request, TransferRequest)
        actor = await _actor(service, request)
        record = await service.transfer_ownership(actor, org, payload["user_id"])
        response = Response.json(OrganizationSerializer(obj=record).data)
        await _refresh_session(service, request, response)
        return response

    # ── API keys ─────────────────────────────────────────────────────────

    if api_key_model is not None:

        @router.get("/orgs/{slug}/keys", name="orgs_keys_list")
        @guard(Require.org_member(), Require.org_scope(ORG_SCOPE_KEYS))
        @api_output(APIKeyListSerializer)
        async def list_keys(request, slug: str):
            """List the organization's API keys.

            The keys that can authenticate by default — the question an
            operator opening this list is asking. ``include_revoked=1`` adds
            the revoked ones kept for the trail. Every key carries its
            ``expires_at``, so a client can show which integrations are about
            to stop working.
            """
            org = await _resolve_org(service, request, slug)
            actor = await _actor(service, request)
            limit, cursor = _page_query(request)
            # bounded: limit is _page_query's bounded_int, 1..REQUEST_MAX_LIMIT
            page = await service.list_api_keys(
                actor,
                org,
                include_revoked=_flag(request, "include_revoked"),
                limit=limit,
                cursor=cursor,
            )
            return APIKeyListSerializer(
                obj={
                    "org_id": org.id,
                    "results": APIKeySerializer(obj=page.items, many=True).data,
                    "next_cursor": page.next_cursor,
                }
            ).data

        @router.post("/orgs/{slug}/keys", name="orgs_keys_create")
        @guard(Require.org_member(), Require.org_scope(ORG_SCOPE_KEYS))
        @api_input(APIKeyCreateRequest)
        @api_output(APIKeyCreatedSerializer)
        async def create_key(request, slug: str):
            """Create an API key.

            Minted through ``OrgService.create_api_key`` — the one key-minting
            authority — so the ``apikey.create`` permission and the
            ``api_key_created`` signal apply to a key made over HTTP exactly as
            to one made in-process. A member whose role no longer carries that
            permission gets a 403 here.

            ``key`` is the only time the raw secret exists outside the caller's
            hands: the database keeps a hash, so it cannot be shown again.

            A key calling this mints only within its own scopes (the service
            refuses anything wider, ``"*"`` included), so a narrow key can
            never produce an unrestricted one that outlives it.
            """
            org = await _resolve_org(service, request, slug)
            payload = await read_serializer_body(request, APIKeyCreateRequest)
            actor = await _actor(service, request)
            principal = request.api_principal
            key, raw_key = await service.create_api_key(
                actor,
                org,
                name=payload["name"],
                scopes=payload["scopes"] or "*",
                expires_at=payload.get("expires_at") or None,
                within=None if principal is None else principal.scopes,
                service_role=payload.get("service_role") or None,
            )
            return Response.json(
                APIKeyCreatedSerializer(obj=key, context={"key": raw_key}).data,
                status=201,
            )

        @router.post("/orgs/{slug}/keys/{key_id:int}/rotate", name="orgs_keys_rotate")
        @guard(Require.org_member(), Require.org_scope(ORG_SCOPE_KEYS))
        @api_input(APIKeyRotateRequest)
        @api_output(APIKeyRotatedSerializer)
        async def rotate_key(request, slug: str, key_id: int):
            """Replace a key, keeping the old one working for an overlap.

            The successor carries the old key's name, scopes and owner; its
            raw ``key`` is shown once. The replaced key keeps authenticating
            until ``previous_expires_at`` — ``overlap_seconds`` from now, never
            later than it would have — and then stops by itself.
            """
            org = await _resolve_org(service, request, slug)
            payload = await read_serializer_body(request, APIKeyRotateRequest)
            actor = await _actor(service, request)
            key, raw_key, old = await service.rotate_api_key(
                actor,
                org,
                key_id,
                overlap=timedelta(seconds=payload["overlap_seconds"]),
                expires_at=payload.get("expires_at") or None,
            )
            return Response.json(
                APIKeyRotatedSerializer(
                    obj=key,
                    context={"key": raw_key, "previous_expires_at": old.expires_at},
                ).data,
                status=201,
            )

        @router.delete("/orgs/{slug}/keys/{key_id:int}", name="orgs_keys_revoke")
        @guard(Require.org_member(), Require.org_scope(ORG_SCOPE_KEYS))
        async def revoke_key(request, slug: str, key_id: int):
            """Revoke an API key.

            Through ``OrgService.revoke_api_key`` — the one revocation path —
            so the permission, the audit line, the cached-verification drop
            and the ``api_key_revoked`` signal apply to a key revoked over
            HTTP exactly as to one revoked from the console. The service
            matches the key by id AND organization in the same statement it
            revokes it in, so one organization can never revoke another's key
            by id, and it deactivates rather than deletes: the verifier checks
            the flag, and a deleted row would erase the trail.
            """
            org = await _resolve_org(service, request, slug)
            actor = await _actor(service, request)
            revoked = await service.revoke_api_key(actor, org, key_id)
            if revoked is None:
                raise HTTPException(404, "API key not found")
            return Response(status=204)

    # ── Usage ────────────────────────────────────────────────────────────

    if engine is not None:

        @router.get("/orgs/{slug}/usage", name="orgs_usage")
        @guard(Require.org_member(), Require.org_scope(ORG_SCOPE_READ))
        @api_output(UsageReportSerializer)
        async def usage(request, slug: str):
            """Organization usage with a per-member breakdown.

            ``members`` lists the organization's ACTIVE members. Pass
            ``include_inactive=1`` to include departed members, whose usage the
            ``total`` counts either way.
            """
            org = await _resolve_org(service, request, slug)
            meter = request.query("meter")
            dimension = request.query("dimension")
            if not meter or not dimension:
                raise HTTPException(400, "'meter' and 'dimension' are required")
            period, start, end = _window(request)
            total = await org_usage(
                engine, org.id, meter, dimension, period, start, end
            )
            breakdown = await member_usage_breakdown(
                engine,
                org.id,
                meter,
                dimension,
                period,
                start,
                end,
                include_inactive=_flag(request, "include_inactive"),
            )
            return UsageReportSerializer(
                obj={
                    "org_id": org.id,
                    "meter": meter,
                    "dimension": dimension,
                    "period": period,
                    # The caller's own window, echoed with its zone.
                    "start": format_datetime(start),
                    "end": format_datetime(end),
                    "total": total,
                    # bounded: one entry per MEMBER of this organization — the
                    # breakdown is grouped by membership inside the meter query,
                    # so the request chose the window and never the width
                    "members": {
                        str(user_id): UsageAggregateSerializer(obj=result).data
                        # bounded: the same per-member grouping, ordered
                        for user_id, result in sorted(breakdown.items())
                    },
                }
            ).data

    # ── Plan ─────────────────────────────────────────────────────────────

    if service.registry is not None:

        @router.get("/orgs/{slug}/plan", name="orgs_plan_get")
        @guard(Require.org_member(), Require.org_scope(ORG_SCOPE_READ))
        @api_output(PlanStateSerializer)
        async def get_plan(request, slug: str):
            """Get the organization's current plan."""
            org = await _resolve_org(service, request, slug)
            plan = await current_plan(org.id, service.registry, db=service.db)
            period = await current_subscription(org.id, service.db)
            usage = await service.seat_usage(org)
            seat_roles: list[str] | None = None
            if usage.seat_roles is not None:
                # bounded: the seat roles of one plan in the registry an
                # operator declared at boot
                seat_roles = list(usage.seat_roles)
            return PlanStateSerializer(
                obj={
                    "org_id": org.id,
                    "plan": plan.name,
                    # The seats the organization has — the subscription's
                    # when a seat count was agreed, else the plan's.
                    "seats": usage.seats,
                    # bounded: the entitlements of one plan in the registry an
                    # operator declared at boot
                    "entitlements": sorted(plan.entitlements),
                    "rate_tier": plan.rate_tier,
                    "seats_used": usage.used,
                    "seat_roles": seat_roles,
                    "seat_available": usage.available,
                    "state": None if period is None else period.state.value,
                    "valid_until": None
                    if period is None or period.valid_until is None
                    else format_datetime(period.valid_until),
                }
            ).data

        @router.put("/orgs/{slug}/plan", name="orgs_plan_set")
        @guard(Require.org_member(), Require.org_scope(ORG_SCOPE_BILLING))
        @api_input(PlanSetRequest)
        @api_output(SubscriptionStateSerializer)
        async def put_plan(request, slug: str):
            """Change the organization's plan — the customer's choice.

            Among the plans the application declared ``self_serve`` only, and
            never with a seat override or a state: those are the operator's
            writes (``subscription.admin``), made through ``OrgService``, the
            ``hyper orgs`` CLI or a billing adapter, not through a route every
            tenant can reach. The subscription's state is left as it is.

            A plan the application never declared is a bad field, answered as
            one: the registry's own lookup failure carries no status, so it
            would otherwise surface as an opaque 500.
            """
            org = await _resolve_org(service, request, slug)
            payload = await read_serializer_body(request, PlanSetRequest)
            _require_known_plan(service, payload["plan"])
            actor = await _actor(service, request)
            period = await service.set_plan(actor, org, payload["plan"])
            return subscription_state(org.id, period)

    return router


__all__ = ["orgs_router"]
