"""Tenancy — the ambient read every scoped query pays.

``get_tenant()`` takes no arguments. A tenant-scoped ``QuerySet`` asks it while
building the WHERE clause, ``TenantMiddleware`` sets it at the top of the
request and resets it at the bottom, and the admin asks it again for every
column it renders: in a multi-tenant application it is read several times per
request from code that has no object of its own to reach the answer through.

The state belongs to the REQUEST, not to the thread — two requests multiplexed
on one event-loop thread must not see each other's tenant — so the shape is a
``ContextVar`` and nothing else is correct. What the curve measures is
therefore not the choice of primitive but its cost: reading a ``ContextVar``
means loading the module-level name that holds it, and a name whose value is an
ordinary object costs a reference count all twenty-four threads contend for.
The `ContextVar.get` itself reads the calling thread's own cache.

``tenant_current``  ``get_tenant()`` with a tenant set, the way a request
                    inside ``TenantMiddleware`` reads it.

Where an application installs organizations, what SETS that tenant is the
organization resolver, and a route that declares a plan entitlement reads the
organization's plan through a process-wide cache; the ``org_*`` rows below
measure both.
"""

from collections.abc import Callable

from benchmarks.scaling.registry import ScalingWorkload, register
from benchmarks.scaling.workloads._fixtures import drive_ready_coroutine, own_str
from benchmarks.scaling.workloads._orgs_fixtures import (
    ENTITLED_FEATURE,
    PLANS,
    org_request,
    session_user,
    warm_plan_entry,
)
from hyperdjango.auth.user import SessionUser
from hyperdjango.guard.evaluator import evaluate_guard
from hyperdjango.guard.requirements import Require
from hyperdjango.guard.types import GuardSpec
from hyperdjango.orgs.guard import register_org_requirements
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.orgs.resolver import make_org_resolver
from hyperdjango.tenancy import (
    ORG_TENANT_TYPE,
    TenantKind,
    TenantStatus,
    TenantVerifier,
    get_tenant,
    make_header_resolver,
    session_tenant_membership,
    set_tenant,
)

_TENANCY_COVERS = ("hyperdjango/tenancy.py", "hyperdjango/tenantref.py")


def make_tenant_current(index: int) -> Callable[[int], None]:
    """The read, with this thread's context carrying a tenant.

    Each thread sets its own tenant id, so the value handed back is not shared
    between threads and the curve is about reaching the variable rather than
    about the object it holds.
    """
    set_tenant(index + 1, kind=TenantKind.ORGANIZATION, slug=f"org-{index}")
    read = get_tenant

    def work(_i: int) -> None:
        read()

    return work


@register
def _tenant_current() -> ScalingWorkload:
    return ScalingWorkload(
        name="tenant_current",
        area="tenancy",
        make_work=make_tenant_current,
        description="get_tenant() inside a tenant-scoped request",
        covers=_TENANCY_COVERS,
    )


# ── The verified tenant resolvers ────────────────────────────────────────────
#
# A header claim through `verified_tenant`: the claim parsed, the caller's
# membership answered from the session, the tenant's status answered from the
# calling thread's cache. The status source here answers without a database
# and never suspends, so after each thread's first call the point measures the
# cache HIT — the per-request shape — not a query.


async def _bench_tenant_active(_tenant_id: int) -> TenantStatus:
    return TenantStatus.ACTIVE


_HEADER_RESOLVER = make_header_resolver(
    TenantVerifier(membership=session_tenant_membership, status=_bench_tenant_active)
)


def make_tenant_header_claim_verified(index: int) -> Callable[[int], None]:
    """A member's ``X-Tenant-ID`` claim, verified, on a warm status cache."""
    tenant_id = index + 1
    user = SessionUser(
        {
            "id": index + 1,
            "username": own_str("bench-user"),
            "tenant_ids": [tenant_id],
        }
    )
    request = org_request(user, {"x-tenant-id": str(tenant_id)})
    resolve = _HEADER_RESOLVER.resolve
    drive = drive_ready_coroutine
    drive(resolve(request))

    def work(_i: int) -> None:
        drive(resolve(request))

    return work


@register
def _tenant_header_claim_verified() -> ScalingWorkload:
    return ScalingWorkload(
        name="tenant_header_claim_verified",
        area="tenancy",
        make_work=make_tenant_header_claim_verified,
        description="header tenant claim through verified_tenant, warm status cache",
        covers=_TENANCY_COVERS,
    )


# ── The organization layer's tenant resolution ───────────────────────────────
#
# An application that installs organizations resolves every request's tenant
# through ONE `OrgResolver` (built by `make_org_resolver`, handed to
# `TenantMiddleware`): an API-key principal, else the session's claim, else the
# session's active organization — from the decoded session alone, with no
# database access. And a route that declares `Require.entitlement(...)` reads
# the organization's plan through the process-wide snapshot cache on every
# request. Each thread's session, user and request are its own; the resolver,
# the guard spec, the plan registry and the plan cache are the process's.

_ORG_RESOLVER = make_org_resolver(OrgPolicy())


def make_org_resolver_active(_index: int) -> Callable[[int], None]:
    """The resolver on a session request with no claim: the active organization."""
    request = org_request(session_user(1))
    resolve = _ORG_RESOLVER

    def work(_i: int) -> None:
        resolve(request)

    return work


def make_org_resolver_header_claim(_index: int) -> Callable[[int], None]:
    """The resolver honouring a header claim on a non-active membership.

    Five memberships, the active one first, the claim naming the third by slug:
    the switch path, answered from the session's by-claim index.
    """
    request = org_request(session_user(5), {"x-org-id": "org-3"})
    resolve = _ORG_RESOLVER

    def work(_i: int) -> None:
        resolve(request)

    return work


def make_org_resolve_or_lookup(_index: int) -> Callable[[int], None]:
    """``resolve_or_lookup``, the coroutine ``TenantMiddleware`` actually awaits.

    No claim, so it falls straight through to the session answer; what this
    adds over ``org_resolver_active`` is the coroutine every request builds and
    drives to reach it.
    """
    request = org_request(session_user(1))
    lookup = _ORG_RESOLVER.resolve_or_lookup
    drive = drive_ready_coroutine

    def work(_i: int) -> None:
        drive(lookup(request))

    return work


register_org_requirements()

#: One guard spec for the process, as ``@guard(...)`` builds one per route at
#: decoration time.
_ENTITLEMENT_SPEC = GuardSpec(
    requirements=(Require.entitlement(ENTITLED_FEATURE, registry=PLANS),),
    route_name="bench_entitlement",
)


def make_org_plan_entitlement_hit(_index: int) -> Callable[[int], None]:
    """``Require.entitlement`` on a request scoped to an organization on ``pro``.

    The plan comes from the process-wide snapshot cache, warmed for an
    organization this point owns (see ``warm_plan_entry`` for why a fresh one):
    one cache hit, one registry lookup, one set membership test, per request.
    """
    org_id = warm_plan_entry()
    set_tenant(org_id, kind=ORG_TENANT_TYPE)
    request = org_request(session_user(1))
    spec = _ENTITLEMENT_SPEC
    evaluate = evaluate_guard
    drive = drive_ready_coroutine

    def work(_i: int) -> None:
        drive(evaluate(request, spec))

    return work


@register
def _org_resolver_active() -> ScalingWorkload:
    return ScalingWorkload(
        name="org_resolver_active",
        area="tenancy",
        make_work=make_org_resolver_active,
        description="OrgResolver on a session request, no claim: the active organization",
        covers=(
            "hyperdjango/orgs/resolver.py",
            "hyperdjango/orgs/policy.py",
            "hyperdjango/auth/user.py",
        ),
    )


@register
def _org_resolver_header_claim() -> ScalingWorkload:
    return ScalingWorkload(
        name="org_resolver_header_claim",
        area="tenancy",
        make_work=make_org_resolver_header_claim,
        description="OrgResolver honouring a header claim on a non-active membership",
        covers=("hyperdjango/orgs/resolver.py",),
    )


@register
def _org_resolve_or_lookup() -> ScalingWorkload:
    return ScalingWorkload(
        name="org_resolve_or_lookup",
        area="tenancy",
        make_work=make_org_resolve_or_lookup,
        description="OrgResolver.resolve_or_lookup driven to completion, no claim",
        covers=("hyperdjango/orgs/resolver.py",),
    )


@register
def _org_plan_entitlement_hit() -> ScalingWorkload:
    return ScalingWorkload(
        name="org_plan_entitlement_hit",
        area="tenancy",
        make_work=make_org_plan_entitlement_hit,
        description="Require.entitlement through evaluate_guard on a warm plan-cache entry",
        covers=(
            "hyperdjango/orgs/plans.py",
            "hyperdjango/orgs/guard.py",
            "hyperdjango/ttlcache.py",
        ),
    )
