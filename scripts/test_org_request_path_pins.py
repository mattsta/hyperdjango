"""The shared objects every organization-scoped request reads by name are pinned.

What was wrong. Three ordinary objects were read by every server thread on
every organization-scoped request. The guard's ``check_principal`` runs
``isinstance(user, _known)`` against a module-level tuple of principal types
that was published as an ordinary tuple, so every guarded request took and
dropped a reference on it. ``TenantRef.is_organization`` — asked by
``current_org_ref`` and ``request_org_id``, so by every organization guard
check and every ``current_principal`` — reads ``TenantKind.ORGANIZATION`` off
a class nobody had pinned, so the member it hands back was an ordinary object
too. And ``current_principal`` stores the module's ``_SESSION_SCOPES`` set
into the principal it builds for every session request. On free-threaded 3.14
an ordinary object read by every thread is a reference count they all contend
for; ``org_current_principal`` read 0.81x at 24 threads (13 % of control).

The fix. The published principal-type tuple is pinned, and republished (and
pinned) only when a registration actually changes it, so repeated
registrations pin nothing new. ``TenantKind`` is ``pin_class``ed, which pins
its string members. ``_SESSION_SCOPES`` is pinned.

What this proves. Each of those objects is immortal after import, a session
principal's scopes are that pinned set, a repeated registration republishes
nothing, and a real registration still takes effect.

# hyper-test: unit
"""

from hyperdjango.auth.user import MembershipEntry, SessionUser
from hyperdjango.guard import principals
from hyperdjango.guard.principals import (
    check_principal,
    known_principal_types,
    register_principal_type,
)
from hyperdjango.guard.types import GuardConfigurationError
from hyperdjango.immortal import is_immortal
from hyperdjango.orgs import context
from hyperdjango.orgs.context import current_principal, org_context
from hyperdjango.orgs.principal import OrgPrincipal
from hyperdjango.request import Request
from hyperdjango.tenancy import ORG_TENANT_TYPE, TenantKind
from hyperdjango.testkit import check, finish, run_main


class _Probe:
    """A principal type registered by this test."""


def test_pins() -> None:
    check(
        "the published principal-type tuple is pinned",
        is_immortal(principals._known) and is_immortal(known_principal_types()),
    )
    check(
        "TenantKind and its organization member are pinned",
        is_immortal(TenantKind)
        and is_immortal(TenantKind.ORGANIZATION)
        and ORG_TENANT_TYPE is TenantKind.ORGANIZATION,
    )
    check("the session scopes set is pinned", is_immortal(context._SESSION_SCOPES))

    request = Request(method="GET", path="/")
    request.user = SessionUser(
        {
            "id": 7,
            "username": "u",
            "orgs": [
                MembershipEntry(
                    id=1, slug="one", name="One", roles=frozenset({"admin"})
                ).to_session()
            ],
            "active_org_id": 1,
            "org_roles": ["admin"],
        }
    )
    with org_context(1):
        principal = current_principal(request)
    check(
        "a session principal holds the pinned scopes set",
        principal is not None and principal.scopes is context._SESSION_SCOPES,
        repr(principal),
    )


def test_registration() -> None:
    before = principals._known
    register_principal_type(OrgPrincipal, "an organization API-key principal")
    check(
        "re-registering a known type republishes nothing",
        principals._known is before,
    )
    try:
        check_principal(_Probe())
        refused = False
    except GuardConfigurationError:
        refused = True
    check("an unregistered type is refused", refused)
    register_principal_type(_Probe, "a type this test declares")
    check(
        "a real registration publishes a new pinned tuple holding the type",
        principals._known is not before
        and _Probe in principals._known
        and is_immortal(principals._known),
    )
    check_principal(_Probe())
    check("and the guard now accepts it", True)


def main() -> bool:
    print("\n── Pinned ──")
    test_pins()
    print("\n── Registration ──")
    test_registration()
    return finish()


if __name__ == "__main__":
    run_main(main)
