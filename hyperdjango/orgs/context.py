"""Active-organization context — reading who the request acts as, and where.

Four reads, one authority:

- :func:`current_org` answers "which organization is this request scoped to",
  reusing the tenancy contextvar rather than introducing a second one. An
  organization *is* a tenant, so there is nothing to keep in sync.
- :func:`require_org_id` is the same answer for a handler that cannot run
  without one: the organization's id, or a 403.
- :func:`org_context` activates one organization for a block of code, for
  background work and tests that run outside a request.
- :func:`current_principal` answers "who is acting": the API-key principal the
  key middleware established, else the session user's active membership
  projected into the same :class:`~hyperdjango.orgs.principal.OrgPrincipal`
  shape, so downstream code has ONE principal type to consume.

Usage:
    from hyperdjango.orgs.context import current_org, current_principal, org_context

    org = current_org()
    if org is not None:
        ...

    with org_context(42):
        rows = await Invoice.objects.all()   # scoped to organization 42
"""

from contextlib import contextmanager

from hyperdjango.auth.user import PrincipalVia
from hyperdjango.exceptions import HTTPException
from hyperdjango.immortal import immortal
from hyperdjango.orgs.principal import OrgPrincipal, roles_in
from hyperdjango.tenancy import (
    ORG_TENANT_TYPE,
    current_org_ref,
    request_org_id,
    tenant_context,
)

# Both live in core tenancy, which owns the contextvar they read and which the
# core rate-limit and metering resolvers can import without pulling this
# package in. Re-exported here because this is where an organization-aware
# application looks for them.
current_org = current_org_ref

# What a session principal's scopes are: a person is not scope-limited. Every
# session principal holds this one set, so it is pinned: an ordinary object
# stored into a principal per request is a reference count every thread
# building one contends for.
_SESSION_SCOPES: frozenset[str] = immortal(frozenset({"*"}))


def require_org_id() -> int:
    """The id of the organization this request is scoped to, or a 403.

    What a handler behind ``Require.org_member()`` names its organization by.
    The guard has already denied a request that resolved to no organization,
    so this refuses only a route wired without it — loudly, rather than
    reading, writing or metering as nobody.
    """
    org = current_org()
    if org is None:
        raise HTTPException(403, "No organization selected")
    return org.tenant_id


@contextmanager
def org_context(org_id: int):
    """Activate one organization for the enclosed block.

    Yields the :class:`~hyperdjango.tenancy.TenantRef` now in effect; the
    previous context is restored on exit, including on an exception.
    """
    with tenant_context(org_id, kind=ORG_TENANT_TYPE) as ref:
        yield ref


def current_principal(request) -> OrgPrincipal | None:
    """The principal this request acts as, or None when it acts as nobody.

    An API-key principal wins: a request authenticated by an organization-owned
    key acts for that organization regardless of any session that may also be
    attached. Otherwise an authenticated user is projected into the same shape,
    scoped to the organization :func:`~hyperdjango.tenancy.request_org_id`
    resolved and carrying that organization's roles — not the session's active
    organization, which a claimed request is deliberately not acting inside. A
    request with neither is None — public.

    A session principal's scopes are ``{"*"}``: a person is not scope-limited,
    so one ``has_scope(principal.scopes, ...)`` answers for both kinds of
    caller. Its permissions are the session's materialized organization
    permissions when the organization is the ACTIVE one and empty otherwise —
    the same fail-closed rule ``Require.org_permission`` applies to a claimed
    organization — so ``principal.has_org_perm`` never answers wider than the
    session does.
    """
    principal = request.api_principal
    if principal is not None:
        return principal

    user = request.user
    if user is None or not user.is_authenticated:
        return None
    org_id = request_org_id(request)
    if org_id is None:
        return None
    # The session already carries this organization's slug and name on the
    # membership entry it materialized, so the projected principal answers with
    # the real ones rather than with an id and two blanks.
    entry = user.org_entry(org_id)
    return OrgPrincipal(
        org_id=org_id,
        user_id=user.id,
        scopes=_SESSION_SCOPES,
        via=PrincipalVia.SESSION,
        org_roles=roles_in(user, org_id),
        org_slug="" if entry is None else entry.slug,
        org_name="" if entry is None else entry.name,
        org_permissions=(
            user.org_permissions if user.org_id == org_id else frozenset()
        ),
    )


__all__ = [
    "ORG_TENANT_TYPE",
    "OrgPrincipal",
    "current_org",
    "current_principal",
    "org_context",
    "require_org_id",
]
