"""Organizational user layer — opt-in membership, roles and plans.

The framework's tenancy primitive isolates rows by tenant; RBAC decides what a
user may do; metering counts what they used. This package supplies the piece
that joins them: a single membership authority answering "which organizations
does this user belong to, in what state", plus the policy object that selects
the product shape built on top of it.

Opt-in in the strict sense: nothing here is imported, no table is created and
no request cost is incurred unless an application installs it. An application
that never touches ``hyperdjango.orgs`` behaves exactly as before.

Two shapes come from one :class:`~hyperdjango.orgs.policy.OrgPolicy`:

- a global user account belonging to many organizations and switching between
  them, and
- an organization-first product where every user belongs to exactly one
  organization, joins by invitation, and the organization is implied.

Membership is materialized into the session once, at login
(:func:`install_session_enrichment`), so the request path costs nothing: the
tenant resolver (:func:`make_org_resolver`) verifies every organization claim
against that session state with no database access, and the guard requirements
(:func:`register_org_requirements`) are set lookups over it.

One call wires all of it (:func:`install_organizations`), in the one order that
works — the installer refuses to run before the application's ``SessionAuth``
rather than let the ordering be wrong silently.

Usage:
    from hyperdjango.auth.sessions import SessionAuth
    from hyperdjango.guard import Require, guard
    from hyperdjango.orgs import install_organizations

    app.use(SessionAuth.from_settings())
    orgs = install_organizations(app, plans=plans)

    @guard(Require.org_role("admin"))
    async def settings_page(request): ...

    await orgs.add_member(actor, org, teammate, roles=("admin",))
"""

import weakref
from dataclasses import dataclass, field

from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.user import Group
from hyperdjango.conf import get_setting
from hyperdjango.immortal import immortal
from hyperdjango.logging import logger
from hyperdjango.metering import (
    Meter,
    MeteringMiddleware,
    PeriodWindow,
    QuotaExceeded,
    enforce_quota,
    period_window,
)
from hyperdjango.migrations import provision_tables
from hyperdjango.orgs.acting import (
    OrgOutcome,
    permission_outcome,
    request_has_org_perm,
    request_org_roles,
    role_outcome,
)
from hyperdjango.orgs.api_keys import (
    OrgAPIKeyAuth,
    OrgAPIKeyMixin,
)
from hyperdjango.orgs.context import (
    ORG_TENANT_TYPE,
    current_org,
    current_principal,
    org_context,
    require_org_id,
)
from hyperdjango.orgs.delivery import (
    InviteDelivery,
    InviteMessage,
    invite_delivery,
    register_invite_delivery,
)
from hyperdjango.orgs.export import (
    ExportChunk,
    jsonable_row,
    org_exporters,
    register_org_exporter,
)
from hyperdjango.orgs.guard import (
    entitlement,
    register_org_requirements,
    seat_available,
)
from hyperdjango.orgs.lifecycle import in_service, lifecycle_statuses, out_of_service
from hyperdjango.orgs.metering import (
    HTTP_REQUESTS_METER,
    deactivate_member_account,
    ensure_org_meters,
    member_account,
    member_usage_breakdown,
    org_account,
    org_usage,
    provision_member_account,
    provision_org_account,
    resolve_account,
)
from hyperdjango.orgs.models import (
    ORG_MODELS,
    Membership,
    MembershipState,
    Organization,
    OrgInvite,
    OrgSlugAlias,
    SubscriptionPeriod,
    SubscriptionState,
    drop_org_tables,
    drop_org_tables_sync,
    ensure_org_tables,
    ensure_org_tables_sync,
)
from hyperdjango.orgs.plans import (
    Enforcement,
    Limit,
    Plan,
    PlanRegistry,
    billable_holdings,
    billable_holdings_source,
    bound_plan_registry,
    cancel_subscription,
    check_limit,
    current_plan,
    current_subscription,
    make_plan_tier_resolver,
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
    OrgShape,
    SignupMode,
)
from hyperdjango.orgs.principal import OrgPrincipal, ServiceActor, SystemActor, roles_in
from hyperdjango.orgs.resolver import make_org_resolver
from hyperdjango.orgs.roles import (
    OrgRole,
    org_role,
    org_roles,
    register_org_role,
    role_group_name,
    role_of_group,
)
from hyperdjango.orgs.roster import (
    RosterEntry,
    RosterQueryError,
    active_members,
    member_roles,
    role_holders,
    roster,
)
from hyperdjango.orgs.service import (
    ORG_PERMISSIONS,
    ORG_ROLE_PERMISSIONS,
    DeletionSchedule,
    InviteConsumedError,
    InviteError,
    InvitePreview,
    InviteRateLimitError,
    InviteRecipientError,
    InviteResult,
    LastOwnerError,
    OrgAuthorizationError,
    OrgInactiveError,
    OrgPublicProfile,
    OrgService,
    OrgValidationError,
    RoleCatalogEntry,
    SeatLimitError,
    UnknownUserError,
    default_invite_engine,
    ensure_org_roles,
    install_personal_org_hook,
    invite_address,
    normalize_slug,
    uninstall_personal_org_hook,
)
from hyperdjango.orgs.session import (
    enrich_session_with_orgs,
    install_session_enrichment,
    switch_active_org,
    uninstall_session_enrichment,
)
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
    subscription_changed,
)
from hyperdjango.orgs.usage import MemberUsage, OrgUsageReport, usage_report
from hyperdjango.signing import SigningKey, TokenEngine
from hyperdjango.tenancy import TenantMiddleware

# ── Exports this package does not import eagerly ─────────────────────────
#
# The admin panel and the JSON routes are the two heavy leaves of the layer:
# between them they pull in the core admin site, the REST framework and the
# serializer machinery. An application that mounts neither should not pay for
# them, and neither should a process that merely touches an organization model
# — importing any submodule of a package runs its ``__init__``, so `hyper
# doctor`, which reads the models to introspect a deployment, was dragging the
# whole admin and REST stack in behind them. Measured: 61 ms of the doctor's
# 313 ms import, which is a quarter of it, for two modules it never calls.
#
# PEP 810 lazy imports, as the framework's own top-level package does: the
# module behind each name is imported the first time the name is used, so
# `from hyperdjango.orgs import orgs_router` keeps working and a process
# that never mounts the routes or the admin never imports them.
lazy from hyperdjango.orgs.admin import register_org_admin
lazy from hyperdjango.orgs.routes import orgs_router

# ── One-call installation ────────────────────────────────────────────────

_INSTALL_ORDER = "SessionAuth → OrgAPIKeyAuth → TenantMiddleware → MeteringMiddleware"

#: The component name the layer reports under in the readiness probe's
#: ``checks`` map, so an operator reading ``/ready`` sees which subsystem is
#: holding the process out of rotation.
_HEALTH_CHECK_NAME = "organizations"


@dataclass(slots=True, frozen=True)
class OrgInstallation:
    """What one ``install_organizations()`` call actually wired.

    One call installs up to three middlewares, a startup hook, a readiness
    check, a login-time session enricher, five guard requirements, optionally a
    personal-organization signal receiver, a router of eleven routes and five
    admin registrations — and used to hand back an ``OrgService`` with no way to
    ask which of those happened. ``hyper routes`` showed the routes; nothing
    showed the rest, so "is metering on in staging" was a question answered by
    reading the service's source.

    Built once at install and kept with the installation, so an operator reads
    it from the log line and a test reads it from
    :func:`describe_organizations`.

    Attributes:
        policy: The EFFECTIVE policy every subsystem was wired with — the one
            the application passed plus the onboarding exemptions the mounted
            routes need, which is not the object the application holds.
        middleware: Class names of the middleware installed, in request order.
        routes_prefix: Where the built-in routes were mounted, or "" when they
            were not.
        routes_mounted: How many routes that added.
        admin: Whether the organization models were registered on an admin.
        switcher: Whether the admin switcher was offered, which needs a switch
            route to post to.
        health_check: The readiness component name, or "" when none.
        plans: Whether a plan registry was supplied, without which the layer is
            unplanned and unseated.
        metered: Whether usage is recorded per request.
        quota_enforcement: Whether a metered cap actually refuses a request.
        personal_org: Whether a personal organization is created per signup.
    """

    policy: OrgPolicy
    middleware: tuple[str, ...] = ()
    routes_prefix: str = ""
    routes_mounted: int = 0
    admin: bool = False
    switcher: bool = False
    health_check: str = ""
    plans: bool = False
    metered: bool = False
    quota_enforcement: bool = False
    personal_org: bool = False

    def summary(self) -> str:
        """One line naming everything that was wired, for the install log."""
        parts = [f"policy={self.policy.membership.value}/{self.policy.signup.value}"]
        parts.append("middleware=" + ("+".join(self.middleware) or "none"))
        parts.append(
            f"routes={self.routes_mounted}@{self.routes_prefix}"
            if self.routes_mounted
            else "routes=none"
        )
        parts.append(
            "admin=" + ("with switcher" if self.switcher else "yes")
            if self.admin
            else "admin=no"
        )
        parts.append(f"readiness={self.health_check or 'none'}")
        parts.append("plans=" + ("yes" if self.plans else "none"))
        if self.metered:
            parts.append(
                "metering=" + ("enforcing" if self.quota_enforcement else "recording")
            )
        else:
            parts.append("metering=off")
        if self.personal_org:
            parts.append("personal_org=yes")
        return ", ".join(parts)


@dataclass(slots=True)
class _Installation:
    """What one application's installation added, so it can be undone.

    Held in a weak-keyed map so a test application that goes out of scope takes
    its record with it and never keeps the application alive.
    """

    service: OrgService
    middleware: list[object] = field(default_factory=list)
    startup: list[object] = field(default_factory=list)
    health_checks: list[str] = field(default_factory=list)
    personal_org: bool = False
    #: What was wired, as the report an operator and a test both read.
    report: OrgInstallation | None = None


_installations: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _installed_middleware(app) -> list[object]:
    """The application's ordered middleware, for the pre-install survey only.

    READ-ONLY. Removal goes through ``app.remove_middleware``, which matches by
    identity and invalidates the cached handler chain; doing it by hand here
    was a way to get one of those two halves wrong.
    """
    return app._middleware._middleware


def installed_service(app) -> OrgService | None:
    """The write authority :func:`install_organizations` put on ``app``, or None.

    What an out-of-band caller — ``hyper orgs``, a management command, a
    migration script — needs from an application it has merely imported: the
    service the application configured, with the concrete API-key model and the
    policy it was built with, rather than a second one guessed from settings.
    """
    record = _installations.get(app)
    return None if record is None else record.service


def describe_organizations(app) -> OrgInstallation | None:
    """What :func:`install_organizations` wired onto ``app``, or None.

    The same record the install log line is built from. ``install_organizations``
    keeps returning the write authority, because that is what every caller goes
    on to use; this is how the rest of the answer is asked for.
    """
    record = _installations.get(app)
    return None if record is None else record.report


def _refuse_unenforced_rejects(plans: PlanRegistry | None, enforcing: bool) -> None:
    """Refuse to install a registry whose REJECT caps would not be enforced.

    A plan declaring ``Enforcement.REJECT`` is a promise that the request is
    denied at the cap. Projecting the quota row and then not reading it is the
    worst of both: the row exists, the usage is recorded exactly, the cap is
    visible in the database — and every request is served. The failure is
    silent and the bill is the first symptom.

    So it is a startup error rather than a runtime surprise, and the message
    names both ways out.
    """
    if enforcing or plans is None:
        return
    offenders = [
        f"{plan.name}.{limit.feature}"
        for plan in plans
        for limit in plan.metered_limits
        if limit.enforcement is Enforcement.REJECT
    ]
    if not offenders:
        return
    raise RuntimeError(
        f"install_organizations(enforce_quotas=False) would leave "
        f"{len(offenders)} REJECT limit(s) declared but unenforced: "
        f"{', '.join(sorted(offenders))}. A REJECT limit promises the request "
        f"is denied at the cap, and with enforcement off the quota row is "
        f"written and never read. Either enforce (drop the argument, or set "
        f"ORG_ENFORCE_QUOTAS=1) or declare those limits as "
        f"Enforcement.WARN, which is what unenforced actually means."
    )


def _refuse_unreachable_personal_orgs(policy: OrgPolicy) -> None:
    """Refuse a policy whose personal organizations could never be created.

    ``personal_org`` creates an organization for each new user from a
    ``post_save`` receiver, with that brand-new user as the actor.
    ``SignupMode.INVITE`` makes organization creation privileged and refuses an
    actor holding neither ``organization.create`` nor staff status — which a
    user one instant old holds neither of. So the receiver raises for every
    signup and ``send_robust`` logs the traceback and swallows it: the user
    exists, the organization does not, and under the default ``ORG_REQUIRE``
    every subsequent request from them is a 403. The symptom — "new users can't
    do anything" — is three layers from the cause, and a launch-day signup
    spike writes one traceback per user.

    The two settings contradict each other, so the contradiction is refused
    here, before anything is wired, naming both of them and both ways out. The
    policy object itself refuses the other contradictory pair
    (``personal_org`` with ``MembershipMode.SINGLE``); this one belongs to the
    installer because it is the installer that decides to attach the hook.
    """
    if policy.personal_org and policy.signup is SignupMode.INVITE:
        raise OrgPolicyError(
            "personal_org requires SignupMode.OPEN: a personal organization is "
            "created for each new user WITH THAT USER as the actor, and "
            "invite-only signup refuses an actor holding neither "
            "'organization.create' nor staff status — which a user created one "
            "instant ago does not hold. Installed as configured, every signup "
            "would raise inside the post_save receiver, be swallowed, and "
            "leave the new user in no organization at all. Set "
            "ORG_SIGNUP='open' to let users create organizations (personal "
            "ones included), or ORG_PERSONAL=0 so users join only the "
            "organizations they are invited to."
        )


def _invite_engine_from(stack: list[object], given: TokenEngine | None) -> TokenEngine:
    """The engine that signs this application's invitation tokens.

    An invitation is a bearer credential, so its token is signed — always. It
    used to be signed only if a service handed ``OrgService`` an engine, which
    nothing did, because this installer had no parameter for one: the unsigned
    branch was not an escape hatch, it was the only path every shipped
    application took, and a forged token could then only be refused by hashing
    it and asking the database.

    ``invite_engine=`` wins when given. Otherwise the engine is the
    application's OWN session signer — the ``TokenEngine`` on its
    ``SessionAuth`` when it configured one, else one built from the secret that
    ``SessionAuth`` already signs its cookies with. Either way the key material
    is what the application configured for its sessions, so invitations are
    exactly as portable across processes and restarts as its sessions are, and
    an operator configures one secret rather than two.
    """
    if given is not None:
        return given
    session_auth = next((mw for mw in stack if isinstance(mw, SessionAuth)), None)
    if session_auth is None:
        raise RuntimeError(
            "install_organizations() requires SessionAuth to be installed "
            f"first — the order is {_INSTALL_ORDER}. Membership is read from "
            "the session, and an invitation is a bearer credential signed with "
            "the application's own session signer, so there is nothing to sign "
            "one with until SessionAuth exists. Call app.use(SessionAuth(...)) "
            "before this, or pass invite_engine=TokenEngine(...) to sign "
            "invitations with key material of their own."
        )
    if session_auth.token_engine is not None:
        return session_auth.token_engine
    return TokenEngine(keys=[SigningKey(secret=session_auth.secret, version=1)])


def _switcher_prefix(
    switch_url_prefix: str | None, mount_routes: bool, routes_prefix: str
) -> str:
    """Where the admin switcher should post, or "" for "do not offer one".

    An explicit prefix is the application saying where its own switch route
    lives, and wins. Otherwise the built-in routes are the only switch route
    there is: mounted, they are at ``routes_prefix``; not mounted, there is
    none, and offering the button anyway is worse than not offering it.
    """
    if switch_url_prefix is not None:
        return switch_url_prefix
    return routes_prefix if mount_routes else ""


def install_organizations(
    app,
    *,
    policy: OrgPolicy | None = None,
    plans: PlanRegistry | None = None,
    api_key_model: type[OrgAPIKeyMixin] | None = None,
    meter_engine=None,
    admin=None,
    mount_routes: bool = True,
    routes_prefix: str = "/api",
    switch_url_prefix: str | None = None,
    enforce_quotas: bool | None = None,
    invite_engine: TokenEngine | None = None,
    invite_delivery: InviteDelivery | str | None = None,
) -> OrgService:
    """Install the organizational layer on ``app`` and return its write authority.

    One call wires every seam the layer needs, in the one order that works:

    1. ``OrgAPIKeyAuth`` (when ``api_key_model`` is given) states who a machine
       caller is, before anything reads it.
    2. ``TenantMiddleware`` with :func:`make_org_resolver` scopes the request to
       an organization the caller is verified to belong to.
    3. ``MeteringMiddleware`` (when ``meter_engine`` is given) records usage
       against the organization account that scoping implies.

    Call it AFTER the application's ``SessionAuth`` — membership lives in the
    session, so nothing here can resolve before the session is loaded — and
    BEFORE any application middleware that reads the tenant, since middleware
    runs in installation order. The ordering is enforced, not merely documented:
    installation fails when no ``SessionAuth`` is on the stack.

    Login-time and startup-time wiring comes with it: the session enricher that
    materializes membership, the ``Require.org_*`` guard requirements, the
    personal-organization hook when the policy asks for one, and a startup hook
    creating the organization tables, the seeded role templates, the API-key
    indexes and the metering tables.

    Args:
        app: The ``HyperApp`` to install onto.
        policy: The product shape. Defaults to :meth:`OrgPolicy.from_settings`.
            When routes are mounted, the policy the layer runs on is this one
            plus the exempt paths its own onboarding routes need
            (``{routes_prefix}/orgs/``, ``{routes_prefix}/invites/``); the
            object passed in is never modified.
        plans: Plan registry. Without one the layer is unplanned and unseated:
            no default subscription, no seat limit, no plan rate tier.
        api_key_model: The application's concrete :class:`OrgAPIKeyMixin` model.
            Given, organization-owned API keys authenticate requests and a
            removed member's keys are revoked with their membership.
        meter_engine: Meter engine. Given, every request meters against the
            caller's organization account and member usage rolls up to it.
        admin: An admin site to register the organization models on. Ignored
            when None.
        mount_routes: Mount the built-in organization routes.
        routes_prefix: Where to mount them.
        switch_url_prefix: Where the admin's organization switcher posts its
            ``/orgs/{slug}/switch``. Defaults to ``routes_prefix`` when the
            built-in routes are mounted, which is the route that handles it.
            With ``mount_routes=False`` there is no such route unless the
            application wrote one, so the switcher is NOT registered and the
            admin gets the organization tables without it — pass this naming
            the prefix your own switch route lives under to have it back.
        invite_engine: Signs invitation tokens, so a forged or tampered one is
            refused with no database read. Defaults to the application's own
            session signer — see :func:`_invite_engine_from`. There is no
            unsigned path.
        invite_delivery: How invitations reach their invitee: an ``async``
            callable taking an ``InviteMessage``, or a name registered with
            ``register_invite_delivery``. Given, every invitation is handed to
            it after its transaction commits and the routes return no token —
            the inviting administrator never holds the invitee's credential.

    Returns:
        The :class:`OrgService` every membership mutation must go through.

    Raises:
        RuntimeError: No ``SessionAuth`` precedes this call, a tenant or
            organization middleware is already installed, or ``app`` already has
            organizations installed. Installation is all-or-nothing; a refusal
            leaves the application untouched.
        OrgPolicyError: The policy asks for personal organizations under
            invite-only signup, a combination in which every personal
            organization creation would be refused.
    """
    if app in _installations:
        raise RuntimeError(
            "install_organizations() has already run for this application. "
            "Installing twice would stack a second resolver and a second "
            "metering pass on every request; build a fresh application instead."
        )

    stack = _installed_middleware(app)
    # WHERE the session middleware sits relative to what this installs is no
    # longer checked here: OrgAPIKeyAuth and SessionAuth both declare the
    # IdentityEstablisher capability, TenantMiddleware and MeteringMiddleware
    # declare that they must sit inside one, and the stack validator enforces
    # that at startup — in both directions, so a SessionAuth added AFTER this
    # call is caught too, which a backwards-looking check here never was. What
    # this call still cannot do without is a session signer to sign invitations
    # with; _invite_engine_from refuses by name when there is none.
    for mw in stack:
        if isinstance(mw, TenantMiddleware):
            raise RuntimeError(
                "TenantMiddleware is already installed. Organizations bring "
                "their own membership-verified resolver; remove the existing "
                "tenant middleware so one authority scopes the request."
            )
        if isinstance(mw, OrgAPIKeyAuth):
            raise RuntimeError(
                "OrgAPIKeyAuth is already installed. install_organizations() "
                "installs it itself from api_key_model."
            )

    policy = policy or OrgPolicy.from_settings()
    # Before anything is wired: a policy whose personal-organization hook could
    # never succeed is refused here rather than failing once per signup inside
    # a swallowed signal.
    _refuse_unreachable_personal_orgs(policy)
    if mount_routes:
        # The routes this call is about to mount that a user with no
        # organization MUST be able to reach, or the product cannot onboard
        # its first user: listing and creating organizations, and accepting an
        # invitation. Under ``require_org`` the tenant middleware denies such a
        # request ahead of every route, so without these exemptions the invite
        # link leads to a 403 and the only way out of it is to already be a
        # member. The effective policy is built ONCE here and is what every
        # subsystem below is wired with; the ``policy`` object the application
        # passed in is left exactly as written, so a service reading its own
        # policy sees its own configuration, not the framework's additions.
        # The deletion and export routes are exempt for the same reason: the
        # owner of an organization pending deletion — often their only one —
        # has no organization to claim, and cancelling or exporting is exactly
        # what they came to do.
        policy = policy.with_exempt_paths(
            f"{routes_prefix}/orgs/",
            f"{routes_prefix}/invites/",
            f"{routes_prefix}/org-deletions/",
            f"{routes_prefix}/org-exports/",
        )
        # The mounted router names the organization in its URLs, so the slug
        # in /orgs/{slug}/... IS the request's claim: a client addresses an
        # organization by its URL alone, without repeating it in the header.
        policy = policy.with_claim_paths(f"{routes_prefix}/orgs/")
    # The application's own pool is preferred, but it is handed over unopened:
    # installation happens at import time and the pool is opened by the server
    # lifespan, which an in-process TestClient never runs. ``OrgService.db``
    # resolves at each use and falls through to ``get_db()`` — the authority the
    # ORM itself uses — while this one is still closed, so the layer works on a
    # test application and on a served one without two ways to configure it.
    service = OrgService(
        app.db,
        policy,
        registry=plans,
        engine=meter_engine,
        api_key_model=api_key_model,
        invite_engine=_invite_engine_from(stack, invite_engine),
        invite_delivery=invite_delivery,
    )
    record = _Installation(service=service)

    install_session_enrichment(policy)
    register_org_requirements()

    if api_key_model is not None:
        key_auth = OrgAPIKeyAuth(model=api_key_model)
        app.use(key_auth)
        record.middleware.append(key_auth)

    # resolve_or_lookup, not the resolver itself: the session's membership
    # list is capped, and a claim naming a membership the cap left out is a
    # true claim the session alone cannot confirm. The bound method is pinned:
    # the middleware reads it off itself on every request.
    tenancy = TenantMiddleware(
        resolve_tenant=immortal(make_org_resolver(policy).resolve_or_lookup)
    )
    app.use(tenancy)
    record.middleware.append(tenancy)

    enforcing = False
    if meter_engine is not None:
        enforcing = (
            bool(get_setting("ORG_ENFORCE_QUOTAS"))
            if enforce_quotas is None
            else enforce_quotas
        )
        _refuse_unenforced_rejects(plans, enforcing)
        # Installed: every request records through it for the serve.
        meter_engine.pin_process_lifetime()
        metering = MeteringMiddleware(
            engine=meter_engine,
            account_resolver=resolve_account,
            quota_enforced=enforcing,
        )
        app.use(metering)
        record.middleware.append(metering)
        # The middleware buffers usage and a background flusher writes it. Stop
        # that flusher on the way down, writing whatever is still pending:
        # without this every deployment loses up to one flush interval of
        # billable usage, rather than only a crash.
        app.on_shutdown(meter_engine.shutdown, after_task_drain=True)

    if policy.personal_org:
        install_personal_org_hook(service)
        record.personal_org = True

    async def _prepare_organizations() -> None:
        """Create everything the layer reads from, before the first request."""
        # One resolution authority with the writes: whatever the service will
        # write through is what gets the tables.
        db = service.db
        await ensure_org_tables(db)
        await ensure_org_roles(db)
        if api_key_model is not None:
            await provision_tables(db, [api_key_model])
        if meter_engine is not None:
            await meter_engine.ensure_tables()
            # Declaring the layer's meters is what makes metering work from the
            # one call: an engine rejects an event on an undeclared meter, so
            # leaving it to the application would make every request fail until
            # someone declared it. One authority, idempotent, shared with the
            # seeds and management commands that bind a plan without ever
            # starting a server.
            await ensure_org_meters(meter_engine)

    app.on_startup(_prepare_organizations)
    record.startup.append(_prepare_organizations)

    async def _organizations_ready() -> bool:
        """Whether this process can actually serve an organization request.

        ``_prepare_organizations`` is a startup hook, and a startup hook that
        raises part-way through leaves the layer half-built: the tables exist
        but the role templates do not, so every membership write fails; or the
        meters were never declared, so every ``set_plan`` fails; or the index
        carrying "one default membership per user" was not created. None of
        that stops the process listening, so without this the readiness probe
        answered healthy and the load balancer sent it traffic.

        It reads the same facts the startup hook writes — the tables, the role
        templates, the declared meter — plus whether the plan registry an
        application configured is actually bound, since an unbound one makes
        every plan guard answer from nothing. One catalog query per table plus
        two small indexed reads, on a probe interval, not a request.
        """
        db = service.db
        for model_cls in ORG_MODELS:
            present = await db.query_val(
                "SELECT to_regclass($1) IS NOT NULL", model_cls._meta.table
            )
            if not present:
                return False
        seeded = (
            await Group.objects.using(db)
            .filter(
                name__in=[role_group_name(role) for role in ORG_ROLE_PERMISSIONS],
                tenant_id__isnull=True,
                org_rank__isnull=False,
            )
            .count()
        )
        if seeded < len(ORG_ROLE_PERMISSIONS):
            return False
        if plans is not None and bound_plan_registry() is None:
            return False
        if meter_engine is not None:
            declared = (
                await Meter.objects.using(db).filter(name=HTTP_REQUESTS_METER).first()
            )
            if declared is None:
                return False
        return True

    app.add_health_check(_HEALTH_CHECK_NAME, _organizations_ready)
    record.health_checks.append(_HEALTH_CHECK_NAME)

    routes_mounted = 0
    if mount_routes:
        # Resolved here rather than at module import: mounting the routes is
        # what pulls the REST and serializer machinery in, and an application
        # that does not mount them never loads it.
        before = len(app.router.routes())
        app.router.include(
            routes_prefix,
            orgs_router(service, api_key_model=api_key_model, engine=meter_engine),
            namespace="orgs",
        )
        routes_mounted = len(app.router.routes()) - before

    switcher_prefix = ""
    if admin is not None:
        # Same: registering the panel is what pulls the admin site in.
        #
        # The switcher posts to {prefix}/orgs/{slug}/switch, so it needs a
        # prefix where that route actually answers. With the built-in routes
        # mounted that is routes_prefix; without them there is no such route
        # unless the application wrote one, and the switcher used to be
        # registered anyway with an empty prefix — a sidebar entry whose every
        # button 404s, offered to an administrator as though it worked.
        switcher_prefix = _switcher_prefix(
            switch_url_prefix, mount_routes, routes_prefix
        )

        register_org_admin(
            admin,
            service=service,
            api_key_model=api_key_model,
            switch_url_prefix=switcher_prefix,
            register_switcher=switcher_prefix != "",
        )

    record.report = OrgInstallation(
        policy=policy,
        middleware=tuple(type(mw).__name__ for mw in record.middleware),
        routes_prefix=routes_prefix if routes_mounted else "",
        routes_mounted=routes_mounted,
        admin=admin is not None,
        switcher=admin is not None and switcher_prefix != "",
        health_check=_HEALTH_CHECK_NAME,
        plans=plans is not None,
        metered=meter_engine is not None,
        quota_enforcement=enforcing,
        personal_org=record.personal_org,
    )
    # One line, at install, naming everything this call wired. An operator
    # comparing two environments reads it instead of reading the source, and it
    # is the only place a wiring difference between staging and production
    # shows up before a request does.
    logger.info("organizations installed: {summary}", summary=record.report.summary())
    _installations[app] = record
    return service


def uninstall_organizations(app) -> bool:
    """Remove an installation from ``app``, returning whether there was one.

    For tests that build several applications in one process: it takes the
    middleware, the startup hook, the login-time enricher and the
    personal-organization hook back out. Mounted routes stay — a router has no
    removal, and a route whose middleware is gone denies rather than leaks.

    The guard requirements also stay attached to ``Require``: registration is
    process-wide and idempotent, and a requirement with no organization context
    denies. Production installs once per process and never calls this.
    """
    record = _installations.pop(app, None)
    if record is None:
        return False

    for mw in record.middleware:
        app.remove_middleware(mw)

    for hook in record.startup:
        if hook in app._on_startup:
            app._on_startup.remove(hook)

    for name in record.health_checks:
        app._health_checks.pop(name, None)

    if record.personal_org:
        uninstall_personal_org_hook()
    uninstall_session_enrichment()
    return True


__all__ = [
    "HTTP_REQUESTS_METER",
    "api_key_created",
    "api_key_revoked",
    "ORG_MODELS",
    "ORG_PERMISSIONS",
    "ORG_ROLE_PERMISSIONS",
    "ORG_TENANT_TYPE",
    "Enforcement",
    "InviteConsumedError",
    "InviteDelivery",
    "InviteError",
    "InviteMessage",
    "InvitePreview",
    "InviteRateLimitError",
    "InviteResult",
    "InviteRecipientError",
    "LastOwnerError",
    "Limit",
    "Membership",
    "MemberUsage",
    "MembershipMode",
    "MembershipState",
    "OrgAPIKeyAuth",
    "OrgAPIKeyMixin",
    "OrgAuthorizationError",
    "OrgInactiveError",
    "OrgInvite",
    "OrgPolicy",
    "OrgPolicyError",
    "OrgShape",
    "OrgPrincipal",
    "OrgPublicProfile",
    "OrgRole",
    "OrgService",
    "OrgValidationError",
    "Organization",
    "Plan",
    "PlanRegistry",
    "RoleCatalogEntry",
    "RosterEntry",
    "RosterQueryError",
    "SeatLimitError",
    "ServiceActor",
    "SystemActor",
    "OrgSlugAlias",
    "OrgUsageReport",
    "PeriodWindow",
    "QuotaExceeded",
    "DeletionSchedule",
    "ExportChunk",
    "jsonable_row",
    "org_exporters",
    "org_purged",
    "org_purging",
    "register_org_exporter",
    "UnknownUserError",
    "SignupMode",
    "SubscriptionPeriod",
    "SubscriptionState",
    "billable_holdings",
    "billable_holdings_source",
    "cancel_subscription",
    "check_limit",
    "current_subscription",
    "entitlement",
    "current_org",
    "current_plan",
    "default_invite_engine",
    "current_principal",
    "OrgOutcome",
    "permission_outcome",
    "request_has_org_perm",
    "request_org_roles",
    "role_outcome",
    "deactivate_member_account",
    "drop_org_tables",
    "drop_org_tables_sync",
    "enforce_quota",
    "enrich_session_with_orgs",
    "ensure_org_meters",
    "ensure_org_roles",
    "ensure_org_tables",
    "ensure_org_tables_sync",
    "OrgInstallation",
    "describe_organizations",
    "install_organizations",
    "installed_service",
    "install_personal_org_hook",
    "install_session_enrichment",
    "in_service",
    "lifecycle_statuses",
    "out_of_service",
    "invite_accepted",
    "active_members",
    "invite_address",
    "invite_created",
    "invite_delivery",
    "invite_revoked",
    "register_invite_delivery",
    "make_org_resolver",
    "make_plan_tier_resolver",
    "member_account",
    "member_roles",
    "member_usage_breakdown",
    "role_holders",
    "roles_in",
    "roster",
    "membership_changed",
    "normalize_slug",
    "org_account",
    "org_changed",
    "org_context",
    "org_created",
    "org_role",
    "org_roles",
    "org_switched",
    "org_usage",
    "period_window",
    "orgs_router",
    "ownership_transferred",
    "provision_member_account",
    "provision_org_account",
    "register_org_admin",
    "register_org_requirements",
    "register_org_role",
    "role_group_name",
    "role_of_group",
    "require_org_id",
    "resolve_account",
    "seats_available",
    "seat_available",
    "set_plan",
    "set_subscription_state",
    "start_trial",
    "subscription_changed",
    "subscription_history",
    "switch_active_org",
    "uninstall_organizations",
    "uninstall_personal_org_hook",
    "uninstall_session_enrichment",
    "usage_report",
]
