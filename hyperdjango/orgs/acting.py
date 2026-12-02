"""What the caller may do in the organization THIS request acts in.

Three organizations live on one request (see ``docs/organizations.md``): the
session's ACTIVE one (``request.user.org_id``, ``.org_roles``,
``.org_permissions``, ``.has_org_perm``, ``.in_org_role`` — fixed at sign-in
or switch), the one the request RESOLVED to (``current_org()`` — which an
``x-org-id`` claim on another membership moves), and the row scope (the same
context). A handler acting in the resolved organization that reads the
session-active readers answers for the wrong organization: a member who is an
admin in one organization and a plain member in another, acting in the second
by claim, would be reported — and, through ``has_org_perm``, authorized — with
the first one's rights.

This module is the one implementation of "may the caller do X here", as the
organization guards decide it and as handlers read it:

* :func:`role_outcome` / :func:`permission_outcome` — the decision, with the
  reason when it is not granted. ``Require.org_role`` and
  ``Require.org_permission`` evaluate exactly these, so a guard and a handler
  can never answer differently.
* :func:`request_org_roles` — the caller's roles in the organization the
  request acts in (a key principal's in its own organization, a session
  user's through :func:`~hyperdjango.orgs.principal.roles_in`); empty when it
  acts in none.
* :func:`request_has_org_perm` — whether the caller may exercise a permission
  there: a superuser may; a key principal when its organization is the
  request's and its creator holds the permission within its scopes; a session
  user when the organization is the session's ACTIVE one and the session
  holds it (a claimed, non-active organization is fail-closed — the session
  materialized no permissions for it).
"""

from hyperdjango.enums import Enum
from hyperdjango.orgs.context import current_org
from hyperdjango.orgs.principal import roles_in
from hyperdjango.request import Request


class OrgOutcome(Enum):
    """How an organization requirement came out for one request."""

    GRANTED = "granted"
    UNAUTHENTICATED = "unauthenticated"
    """No key and no signed-in user: told to authenticate wherever addressed."""
    NO_ORG = "no_org"
    """The request acts in no organization."""
    NOT_MEMBER = "not_member"
    """A session user with no membership of the request's organization."""
    LACKS = "lacks"
    """A known caller without the role or permission there."""


def _caller_or_none(request: Request) -> OrgOutcome | None:
    """UNAUTHENTICATED when the request carries no caller, else None."""
    user = request.user
    if request.api_principal is None and (user is None or not user.is_authenticated):
        return OrgOutcome.UNAUTHENTICATED
    return None


def role_outcome(request: Request, role: str) -> OrgOutcome:
    """Whether the caller holds ``role`` in the organization the request acts in."""
    missing = _caller_or_none(request)
    if missing is not None:
        return missing
    org = current_org()
    if org is None:
        return OrgOutcome.NO_ORG
    org_id = org.tenant_id
    principal = request.api_principal
    if principal is not None:
        if principal.org_id != org_id or role not in principal.org_roles:
            return OrgOutcome.LACKS
        return OrgOutcome.GRANTED
    if role in roles_in(request.user, org_id):
        return OrgOutcome.GRANTED
    return OrgOutcome.LACKS


def permission_outcome(request: Request, codename: str) -> OrgOutcome:
    """Whether the caller may exercise ``codename`` in the organization the
    request acts in."""
    missing = _caller_or_none(request)
    if missing is not None:
        return missing
    org = current_org()
    if org is None:
        return OrgOutcome.NO_ORG
    org_id = org.tenant_id
    principal = request.api_principal
    if principal is not None:
        if principal.org_id == org_id and principal.has_org_perm(codename):
            return OrgOutcome.GRANTED
        return OrgOutcome.LACKS
    user = request.user
    if user.is_superuser:
        return OrgOutcome.GRANTED
    if user.org_entry(org_id) is None:
        return OrgOutcome.NOT_MEMBER
    # The session materialized permissions for its ACTIVE organization only;
    # a claimed one is answered fail-closed rather than with another
    # organization's grants.
    if user.org_id != org_id:
        return OrgOutcome.LACKS
    if user.has_org_perm(codename):
        return OrgOutcome.GRANTED
    return OrgOutcome.LACKS


def request_org_roles(request: Request) -> frozenset[str]:
    """The caller's roles in the organization this request acts in; empty when
    it acts in none or nobody is calling."""
    if _caller_or_none(request) is not None:
        return frozenset()
    org = current_org()
    if org is None:
        return frozenset()
    principal = request.api_principal
    if principal is not None:
        return principal.org_roles if principal.org_id == org.tenant_id else frozenset()
    return roles_in(request.user, org.tenant_id)


def request_has_org_perm(request: Request, codename: str) -> bool:
    """Whether the caller may exercise ``codename`` in the organization this
    request acts in — exactly what ``Require.org_permission`` admits."""
    return permission_outcome(request, codename) is OrgOutcome.GRANTED


__all__ = [
    "OrgOutcome",
    "permission_outcome",
    "request_has_org_perm",
    "request_org_roles",
    "role_outcome",
]
