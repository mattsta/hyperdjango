"""Organization guard requirements — ``Require.org_member`` and friends.

Five requirements evaluated against the organization resolved for THIS request
(:func:`~hyperdjango.orgs.context.current_org`), never against a
client-supplied value, and one about how the caller authenticated:

``Require.org_member()``
    The request is scoped to an organization the caller belongs to.
``Require.org_role(role)``
    The caller holds ``role`` inside that organization.
``Require.org_permission(codename)``
    The caller holds ``codename`` inside that organization.
``Require.entitlement(feature)``
    The organization's plan grants ``feature``.
``Require.seat_available()``
    The organization's plan has room for one more active member.
``Require.session()``
    The caller is a person signed in with a session — not an API key.
``Require.org_scope(scope)``
    An API-key caller's scopes grant ``scope``; a session caller passes.

The first three do no database work at all. ``entitlement`` reads the plan
through the process-wide subscription snapshot cache, so it costs no query on
the common path and one on a cold or expired entry. ``seat_available`` counts
the organization's active members, which is one indexed query by design: it
guards the routes that ADD a member, where the whole question is what the count
is right now and a cached seat count is a seat sold twice.

Declaring these two on the route instead of checking them in the handler body
is what puts a plan refusal on the guard path, where it is counted in
``hyperdjango_guard_denials_total``, written to the security log and logged as
a denial like every other refusal. A bare ``raise HTTPException(403)`` three
lines into a handler is none of those things.

They attach to ``Require`` through :func:`register_org_requirements`, which
uses the guard package's registration hook — the guard package itself imports
nothing from here, so an application that never installs organizations sees the
built-in requirement surface unchanged.

Two limits are deliberate, and both fail closed:

- **Permissions are materialized for the ACTIVE organization only.** A request
  that claims a different membership through the selection header gets exact
  ROLE checks (each membership carries its own roles in the session), but a
  permission check there is denied unless the caller is a superuser. Computing
  permissions for every membership at login would grow the session without
  bound; a client that needs organization permissions switches into the
  organization, which rebuilds the session under it.
- **An API-key principal acts as its creator, narrowed by its scopes.** The
  principal carries the creating member's current roles and permissions in the
  organization, so ``org_permission`` passes a key only for a permission its
  creator holds AND its scopes grant (``"*"``, or the permission named as a
  scope). A key the organization owns has no creator and passes no permission
  check. A key whose creator is no longer an active member never becomes a
  principal at all.

Usage:
    from hyperdjango.guard import Require, guard
    from hyperdjango.orgs.guard import register_org_requirements

    register_org_requirements()

    @guard(Require.org_member(), Require.org_role("admin"))
    async def delete_project(request): ...
"""

import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from hyperdjango.database import get_db
from hyperdjango.guard.requirements import Require
from hyperdjango.guard.types import (
    DenyReason,
    GuardContext,
    GuardDenial,
    GuardRequirement,
    RequirementKind,
)
from hyperdjango.identity import check_scope_name, has_scope
from hyperdjango.immortal import immortal, object_setattr, pin_class
from hyperdjango.orgs.acting import OrgOutcome, permission_outcome, role_outcome
from hyperdjango.orgs.context import current_org
from hyperdjango.orgs.plans import (
    PlanRegistry,
    bound_plan_registry,
    cached_plan,
    current_plan,
    seats_available,
)
from hyperdjango.orgs.roster import count_seat_holders

_NO_ORG = "Organization required"
_NOT_MEMBER = "Not a member of this organization"
_NOT_AUTHENTICATED = "Authentication required"

# The scope vocabulary of the organization routes. A key minted with one of
# these (or "*") may call the routes that declare it; the scopes of a key are
# otherwise the application's own vocabulary and this layer reads no others.
# Every scope is written to the platform's rule, ``<area>.<verb>``
# (hyperdjango.identity.SCOPE_SEPARATOR).
ORG_SCOPE_READ = "orgs.read"
ORG_SCOPE_MEMBERS = "orgs.members"
ORG_SCOPE_KEYS = "orgs.keys"
ORG_SCOPE_BILLING = "orgs.billing"
ORG_SCOPE_SETTINGS = "orgs.settings"
ORG_SCOPE_AUDIT = "orgs.audit"
ORG_SCOPES: tuple[str, ...] = (
    ORG_SCOPE_READ,
    ORG_SCOPE_MEMBERS,
    ORG_SCOPE_KEYS,
    ORG_SCOPE_BILLING,
    ORG_SCOPE_SETTINGS,
    ORG_SCOPE_AUDIT,
)


def _resolved_org_id() -> int | None:
    """The organization id this request is scoped to, or None."""
    org = current_org()
    return None if org is None else org.tenant_id


# ── Compiled checks ──────────────────────────────────────────────────────────
#
# The five requirements a route declares most — membership, role, permission,
# session-only, scope — are evaluated on every organization-scoped request, and
# they used to be closures: each call read its role, codename or deny message
# out of closure CELLS the route's every thread shares, and built the denial
# message with an f-string before knowing whether it would deny, then threw it
# away on the allow path. A shared cell does not parallelise even when what it
# holds is immortal, and neither does the reference count of the closure
# itself, which is what the guard reads as ``evaluate_fn`` on every call.
#
# Each is now a small frozen record holding what the check reads — the role or
# codename and every message it could answer with, all decided when the route
# is declared — and its ``evaluate`` method. The record, the bound method the
# guard calls and the requirement that carries it are pinned, so the per-call
# reads are of immortal objects. Pinning is safe because a declaration lives
# as long as the route it guards; and it is BOUNDED because declarations are
# memoised on what they declare: calling ``Require.org_role("admin")`` again,
# from anywhere, returns the one requirement already built, so no amount of
# re-declaring grows what is pinned.


@dataclass(slots=True, frozen=True, init=False)
class _MemberCheck:
    """``Require.org_member()``, compiled."""

    no_org: str
    not_member: str

    def __init__(self, no_org: str, not_member: str) -> None:
        object_setattr(self, "no_org", immortal(no_org))
        object_setattr(self, "not_member", immortal(not_member))

    async def evaluate(self, request: Any, ctx: GuardContext) -> GuardDenial | None:
        principal = request.api_principal
        user = request.user
        # Identity before organization: an anonymous caller with no API key
        # gets 401, not a 403 about an organization it never claimed. Keys carry
        # their own identity, so they are never "unauthenticated" here.
        if principal is None and (user is None or not user.is_authenticated):
            return GuardDenial(DenyReason.NOT_AUTHENTICATED, _NOT_AUTHENTICATED)

        org = current_org()
        if org is None:
            return GuardDenial(DenyReason.FORBIDDEN, self.no_org)
        org_id = org.tenant_id

        if principal is not None:
            if principal.org_id != org_id:
                return GuardDenial(DenyReason.FORBIDDEN, self.not_member)
            ctx.metadata["org_id"] = org_id
            return None

        if user.org_entry(org_id) is None:
            return GuardDenial(DenyReason.FORBIDDEN, self.not_member)
        ctx.metadata["org_id"] = org_id
        return None


@dataclass(slots=True, frozen=True, init=False)
class _RoleCheck:
    """``Require.org_role(role)``, compiled."""

    role: str
    no_org: str
    lacks_role: str

    def __init__(self, role: str, no_org: str, lacks_role: str) -> None:
        object_setattr(self, "role", immortal(role))
        object_setattr(self, "no_org", immortal(no_org))
        object_setattr(self, "lacks_role", immortal(lacks_role))

    async def evaluate(self, request: Any, ctx: GuardContext) -> GuardDenial | None:
        # The decision is acting.role_outcome — the one a handler's
        # request_org_roles reads — so the guard and the handler agree.
        # Identity before organization, the same order org_member uses: an
        # anonymous caller is told to authenticate wherever it is addressed;
        # only a caller the platform can name is told what it lacks.
        outcome = role_outcome(request, self.role)
        if outcome is OrgOutcome.GRANTED:
            return None
        if outcome is OrgOutcome.UNAUTHENTICATED:
            return GuardDenial(DenyReason.NOT_AUTHENTICATED, _NOT_AUTHENTICATED)
        if outcome is OrgOutcome.NO_ORG:
            return GuardDenial(DenyReason.FORBIDDEN, self.no_org)
        return GuardDenial(DenyReason.FORBIDDEN, self.lacks_role)


@dataclass(slots=True, frozen=True, init=False)
class _PermissionCheck:
    """``Require.org_permission(codename)``, compiled."""

    codename: str
    no_org: str
    not_member: str
    lacks_permission: str

    def __init__(
        self, codename: str, no_org: str, not_member: str, lacks_permission: str
    ) -> None:
        object_setattr(self, "codename", immortal(codename))
        object_setattr(self, "no_org", immortal(no_org))
        object_setattr(self, "not_member", immortal(not_member))
        object_setattr(self, "lacks_permission", immortal(lacks_permission))

    async def evaluate(self, request: Any, ctx: GuardContext) -> GuardDenial | None:
        # acting.permission_outcome is the decision request_has_org_perm reads.
        outcome = permission_outcome(request, self.codename)
        if outcome is OrgOutcome.GRANTED:
            return None
        if outcome is OrgOutcome.UNAUTHENTICATED:
            return GuardDenial(DenyReason.NOT_AUTHENTICATED, _NOT_AUTHENTICATED)
        if outcome is OrgOutcome.NO_ORG:
            return GuardDenial(DenyReason.FORBIDDEN, self.no_org)
        if outcome is OrgOutcome.NOT_MEMBER:
            return GuardDenial(DenyReason.FORBIDDEN, self.not_member)
        return GuardDenial(DenyReason.FORBIDDEN, self.lacks_permission)


@dataclass(slots=True, frozen=True, init=False)
class _SessionCheck:
    """``Require.session()``, compiled."""

    key_refused: str

    def __init__(self, key_refused: str) -> None:
        object_setattr(self, "key_refused", immortal(key_refused))

    async def evaluate(self, request: Any, ctx: GuardContext) -> GuardDenial | None:
        if request.api_principal is not None or request.api_key_valid:
            return GuardDenial(DenyReason.FORBIDDEN, self.key_refused)
        user = request.user
        if user is None or not user.is_authenticated:
            return GuardDenial(DenyReason.NOT_AUTHENTICATED, _NOT_AUTHENTICATED)
        return None


@dataclass(slots=True, frozen=True, init=False)
class _ScopeCheck:
    """``Require.org_scope(scope)``, compiled."""

    scope: str
    out_of_scope: str

    def __init__(self, scope: str, out_of_scope: str) -> None:
        object_setattr(self, "scope", immortal(scope))
        object_setattr(self, "out_of_scope", immortal(out_of_scope))

    async def evaluate(self, request: Any, ctx: GuardContext) -> GuardDenial | None:
        principal = request.api_principal
        if principal is None or has_scope(principal.scopes, self.scope):
            return None
        return GuardDenial(DenyReason.FORBIDDEN, self.out_of_scope)


_CompiledCheck = (
    _MemberCheck | _RoleCheck | _PermissionCheck | _SessionCheck | _ScopeCheck
)

#: Every compiled requirement, by what it declares: its factory's name, its
#: argument and its deny message. Written only while routes are declared,
#: under the lock; a request never reads it.
# not-request-path: read and written only by the Require.org_* factories while a route is declared; a request reads the pinned requirement it returned, never this table.
_DECLARED: dict[tuple[str, str, str], GuardRequirement] = immortal({})
_declared_lock = threading.Lock()


def _declare(
    key: tuple[str, str, str], name: str, build: Callable[[], _CompiledCheck]
) -> GuardRequirement:
    """The pinned requirement for ``key``, compiled on its first declaration."""
    with _declared_lock:
        requirement = _DECLARED.get(key)
        if requirement is None:
            check = immortal(build())
            requirement = immortal(
                GuardRequirement(
                    kind=RequirementKind.PRECONDITION,
                    name=immortal(name),
                    evaluate_fn=immortal(check.evaluate),
                )
            )
            _DECLARED[immortal(key)] = requirement
    return requirement


def org_member(*, deny_message: str = "") -> GuardRequirement:
    """Require the caller to be a member of the request's organization.

    Records the organization id in ``ctx.metadata["org_id"]`` so later
    requirements and the handler read one resolved value.
    """
    return _declare(
        ("org_member", "", deny_message),
        "org_member",
        lambda: _MemberCheck(
            no_org=deny_message or _NO_ORG,
            not_member=deny_message or _NOT_MEMBER,
        ),
    )


def org_role(role: str, *, deny_message: str = "") -> GuardRequirement:
    """Require the caller to hold ``role`` inside the request's organization."""
    return _declare(
        ("org_role", role, deny_message),
        f"org_role:{role}",
        lambda: _RoleCheck(
            role=role,
            no_org=deny_message or _NO_ORG,
            lacks_role=deny_message or f"Requires {role} role in this organization",
        ),
    )


def org_permission(codename: str, *, deny_message: str = "") -> GuardRequirement:
    """Require ``codename`` inside the request's organization.

    See the module docstring for the two fail-closed limits: a non-active
    claimed organization, and an API key whose creator lacks the permission or
    whose scopes do not grant it, are denied.
    """
    return _declare(
        ("org_permission", codename, deny_message),
        f"org_permission:{codename}",
        lambda: _PermissionCheck(
            codename=codename,
            no_org=deny_message or _NO_ORG,
            not_member=deny_message or _NOT_MEMBER,
            lacks_permission=(
                deny_message or f"Requires '{codename}' permission in this organization"
            ),
        ),
    )


def session_caller(*, deny_message: str = "") -> GuardRequirement:
    """Require a caller signed in with a SESSION, not an API key.

    For every route that issues or rebuilds a session: switching, creating an
    organization, accepting an invitation, leaving, transferring ownership. A
    key is authorized inside one organization, for its scopes; a session is its
    creator's whole identity — every organization they belong to and every
    site-wide group they hold, for the session's lifetime and past the key's
    revocation. Minting one for a key exchanges an integration credential for
    an interactive login, so a request that presented a key is refused here
    whatever else it carries. One attribute read, on those routes only.
    """
    return _declare(
        ("session", "", deny_message),
        "session",
        lambda: _SessionCheck(
            key_refused=(
                deny_message
                or "Sessions are not issued to API keys; sign in to do this."
            ),
        ),
    )


def org_scope(scope: str, *, deny_message: str = "") -> GuardRequirement:
    """Require an API-key caller's scopes to grant ``scope``.

    A key acts for its creator, but only as far as its scopes say: a key minted
    ``orgs.read`` for a dashboard must not add members or mint keys with the
    creator's whole authority. A session caller passes — a person is not
    scope-limited, and their roles and permissions are checked where the route
    checks them. So does a request with no identity, which the membership
    requirement beside this one refuses. The check is a set membership test on
    the principal the key middleware already built; no database work.

    Raises:
        ValueError: ``scope`` is not written to the platform's scope rule
            (:func:`~hyperdjango.identity.check_scope_name`).
    """
    check_scope_name(scope)
    return _declare(
        ("org_scope", scope, deny_message),
        f"org_scope:{scope}",
        lambda: _ScopeCheck(
            scope=scope,
            out_of_scope=(
                deny_message or f"This API key's scopes do not include {scope!r}"
            ),
        ),
    )


for _check_class in (
    _MemberCheck,
    _RoleCheck,
    _PermissionCheck,
    _SessionCheck,
    _ScopeCheck,
):
    pin_class(_check_class)

del _check_class


def _registry_for(registry: PlanRegistry | None) -> PlanRegistry:
    """The registry a plan requirement evaluates against.

    The explicit one when the call site gave one, otherwise the process's
    bound registry. With neither, the guard fails rather than guessing: an
    application with no plans has no entitlements to grant, and answering
    "allowed" there would turn a missing configuration into an open door.
    """
    resolved = registry if registry is not None else bound_plan_registry()
    if resolved is None:
        raise RuntimeError(
            "no PlanRegistry is bound, so a plan requirement cannot be "
            "evaluated. Pass plans= to install_organizations (or build "
            "OrgService with registry=), or pass registry= to the requirement."
        )
    return resolved


def entitlement_denial(plan: str, feature: str, registry: PlanRegistry) -> str:
    """What an organization on ``plan`` refused ``feature`` reads: its plan,
    and the plans that grant the feature -- the ones it could move to -- or
    that none does. Built on the denial path only."""
    granting = registry.plans_granting(feature)
    if not granting:
        return f"The {plan!r} plan does not include {feature!r}, and no plan does."
    named = ", ".join(repr(name) for name in granting)
    return (
        f"The {plan!r} plan does not include {feature!r}. Plans that include "
        f"it: {named}."
    )


@dataclass(slots=True, frozen=True, init=False)
class _EntitlementCheck:
    """``Require.entitlement(feature)``, compiled.

    The plan is answered by :func:`~hyperdjango.orgs.plans.cached_plan` — the
    calling thread's own front, else the shared snapshot map, with no coroutine
    — and only a miss awaits :func:`~hyperdjango.orgs.plans.current_plan`,
    which reads through. ``registry`` is the one the declaration named, or None
    for the process's bound registry, resolved per request because an
    application binds it after its routes are declared.

    The default denial names the plan the organization is on, which is known
    only at evaluation, so it is built on the denial path alone; an overriding
    ``deny_message`` is decided at declaration.
    """

    feature: str
    registry: PlanRegistry | None
    no_org: str
    deny_message: str

    def __init__(
        self,
        feature: str,
        registry: PlanRegistry | None,
        no_org: str,
        deny_message: str,
    ) -> None:
        object_setattr(self, "feature", immortal(feature))
        object_setattr(self, "registry", immortal(registry))
        object_setattr(self, "no_org", immortal(no_org))
        object_setattr(self, "deny_message", immortal(deny_message))

    async def evaluate(self, request: Any, ctx: GuardContext) -> GuardDenial | None:
        org = current_org()
        if org is None:
            return GuardDenial(DenyReason.FORBIDDEN, self.no_org)
        org_id = org.tenant_id
        registry = self.registry
        if registry is None:
            registry = _registry_for(None)
        plan = cached_plan(org_id, registry)
        if plan is None:
            plan = await current_plan(org_id, registry)
        if plan.has(self.feature):
            return None
        return GuardDenial(
            DenyReason.FORBIDDEN,
            self.deny_message or entitlement_denial(plan.name, self.feature, registry),
        )


pin_class(_EntitlementCheck)

#: Every compiled entitlement requirement, by what it declares: the feature,
#: the deny message and the identity of the registry it names (0 for the bound
#: one). The record holds — and pins — that registry, so the identity is never
#: reused while the entry exists.
# not-request-path: read and written only by Require.entitlement while a route is declared; a request reads the pinned requirement it returned, never this table.
_DECLARED_ENTITLEMENTS: dict[tuple[str, str, int], GuardRequirement] = immortal({})


def entitlement(
    feature: str,
    *,
    registry: PlanRegistry | None = None,
    deny_message: str = "",
) -> GuardRequirement:
    """Require the request's organization to be on a plan that grants ``feature``.

    The verb for :attr:`~hyperdjango.orgs.plans.Plan.entitlements`. The plan is
    the one the organization currently ACTS under — a canceled or past-due
    subscription has already degraded to the registry's default plan, so a
    delinquent account loses its paid features here without any separate check.

    The denial names the plan the organization is on and the feature it lacks,
    because the only useful answer to an entitlement refusal is which plan to
    upgrade from.
    """
    key = (feature, deny_message, 0 if registry is None else id(registry))
    with _declared_lock:
        requirement = _DECLARED_ENTITLEMENTS.get(key)
        if requirement is None:
            check = immortal(
                _EntitlementCheck(
                    feature=feature,
                    registry=registry,
                    no_org=deny_message or _NO_ORG,
                    deny_message=deny_message,
                )
            )
            requirement = immortal(
                GuardRequirement(
                    kind=RequirementKind.PRECONDITION,
                    name=immortal(f"entitlement:{feature}"),
                    evaluate_fn=immortal(check.evaluate),
                )
            )
            _DECLARED_ENTITLEMENTS[immortal(key)] = requirement
    return requirement


def seat_available(
    *,
    registry: PlanRegistry | None = None,
    deny_message: str = "",
) -> GuardRequirement:
    """Require the request's organization to have room for one more member.

    For the routes that grow a team — invite, add a member, accept on behalf of
    one. The count is the organization's ACTIVE memberships, read at evaluation
    time; invited and suspended memberships hold no seat, which is what makes
    an invitation that nobody accepts cost nothing. Under a plan with
    ``seat_roles`` whether a request takes a seat depends on the roles it
    grants, which this guard — evaluated before the body is read — cannot
    know, so it passes and the service decides.

    This does not replace the seat check inside
    :class:`~hyperdjango.orgs.service.OrgService`, which runs in the same
    transaction as the membership write and is what actually makes the limit
    true. It refuses the request earlier, on the guard path, so a caller gets a
    403 naming the seat count instead of a 409 out of a handler, and so the
    refusal is counted and logged like every other denial.
    """

    async def _evaluate(request: Any, ctx: GuardContext) -> GuardDenial | None:
        org_id = _resolved_org_id()
        if org_id is None:
            return GuardDenial(DenyReason.FORBIDDEN, deny_message or _NO_ORG)
        resolved = _registry_for(registry)
        plan = await current_plan(org_id, resolved)
        if plan.seat_roles is not None:
            # Under seat roles, whether this request takes a seat depends on
            # the roles it grants, which a guard evaluated before the body is
            # read cannot know. The service decides it, under the
            # organization's row lock, with the roles in hand.
            return None
        active = await count_seat_holders(get_db(), org_id, None)
        if await seats_available(org_id, resolved, active):
            return None
        return GuardDenial(
            DenyReason.FORBIDDEN,
            deny_message
            or (
                f"The organization's plan has no seat left; {active} are in "
                f"use. Remove a member or move to a plan with more seats."
            ),
        )

    return GuardRequirement(
        kind=RequirementKind.PRECONDITION,
        name="seat_available",
        evaluate_fn=_evaluate,
    )


def register_org_requirements() -> None:
    """Attach the organization requirements to ``Require``.

    Idempotent, so installing organizations for several applications in one
    process registers one set of requirements.
    """
    Require.register("org_member", org_member)
    Require.register("org_role", org_role)
    Require.register("org_permission", org_permission)
    Require.register("entitlement", entitlement)
    Require.register("seat_available", seat_available)
    Require.register("session", session_caller)
    Require.register("org_scope", org_scope)


__all__ = [
    "ORG_SCOPES",
    "ORG_SCOPE_AUDIT",
    "ORG_SCOPE_BILLING",
    "ORG_SCOPE_KEYS",
    "ORG_SCOPE_MEMBERS",
    "ORG_SCOPE_READ",
    "ORG_SCOPE_SETTINGS",
    "entitlement",
    "org_member",
    "org_permission",
    "org_role",
    "org_scope",
    "register_org_requirements",
    "seat_available",
    "session_caller",
]
