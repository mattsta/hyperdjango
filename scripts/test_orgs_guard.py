"""Organization guard requirements: allow and deny for every caller shape.

``Require.org_member`` / ``org_role`` / ``org_permission`` evaluate against the
organization resolved for the request, so these checks drive each requirement
under an explicit organization context and assert the decision for:

- a session user in their ACTIVE organization,
- a session user in an organization they claimed but have not switched to
  (roles come from that membership's own entry; permissions deny by design),
- a non-member and an anonymous caller,
- an API-key principal (roles from the principal, permissions only on ``"*"``),
- no organization context at all.

The handler's readers, ``request_org_roles`` and ``request_has_org_perm``, answer
exactly as the guards decide for every caller shape and organization — the
guards evaluate the same decisions — while the session readers
(``user.org_roles``, ``user.has_org_perm``) name the ACTIVE organization's
rights in a claimed one: the defect the request readers exist to end.

Also pins the registration hook: the requirements attach to ``Require`` without
the guard package importing the organizations package, and registering twice is
a no-op while a conflicting name is refused.

# hyper-test: unit
"""

import asyncio

from hyperdjango.auth.user import AnonymousUser, SessionUser
from hyperdjango.guard.requirements import Require
from hyperdjango.guard.types import DenyReason, GuardContext
from hyperdjango.orgs.acting import request_has_org_perm, request_org_roles
from hyperdjango.orgs.context import org_context
from hyperdjango.orgs.guard import register_org_requirements
from hyperdjango.orgs.principal import OrgPrincipal
from hyperdjango.request import Request
from hyperdjango.tenancy import TenantKind, tenant_context
from hyperdjango.testkit import check, finish, run_main

ACME = {"id": 7, "slug": "acme", "name": "Acme", "default": True, "roles": ["admin"]}
GLOBEX = {
    "id": 9,
    "slug": "globex",
    "name": "Globex",
    "default": False,
    "roles": ["billing"],
}


def member_user(**overrides) -> SessionUser:
    data = {
        "id": 1,
        "username": "m",
        "groups": [],
        "permissions": [],
        "orgs": [ACME, GLOBEX],
        "active_org_id": 7,
        "org_roles": ["admin"],
        "org_permissions": ["project.change_project", "change_project"],
    }
    data.update(overrides)
    return SessionUser(data)


def make_request(user=None, principal=None) -> Request:
    request = Request(method="GET", path="/")
    request.user = user
    request.api_principal = principal
    return request


async def decide(requirement, request, org_id: int | None) -> tuple[bool, object]:
    """Evaluate one requirement under ``org_id``; returns (allowed, denial)."""
    ctx = GuardContext()
    if org_id is None:
        denial = await requirement.evaluate_fn(request, ctx)
    else:
        with org_context(org_id):
            denial = await requirement.evaluate_fn(request, ctx)
    return denial is None, denial


async def run_tests() -> None:
    register_org_requirements()
    check(
        "register_org_requirements is idempotent", register_org_requirements() is None
    )

    conflict = None
    try:
        Require.register("org_role", lambda *a, **k: None)
    except ValueError as exc:
        conflict = str(exc)
    check(
        "a conflicting registration for an existing name is refused",
        conflict is not None,
        conflict,
    )
    check("Require.org_member is attached", callable(Require.org_member))
    check("Require.org_role is attached", callable(Require.org_role))
    check("Require.org_permission is attached", callable(Require.org_permission))

    member = Require.org_member()
    admin = Require.org_role("admin")
    billing = Require.org_role("billing")
    perm = Require.org_permission("change_project")

    # ── Session user, active organization ────────────────────────────────
    request = make_request(member_user())
    allowed, _ = await decide(member, request, 7)
    check("member passes org_member in the active organization", allowed)
    allowed, _ = await decide(admin, request, 7)
    check("active-organization role passes", allowed)
    allowed, denial = await decide(billing, request, 7)
    check(
        "a role the user lacks in the active organization denies",
        not allowed and denial.reason is DenyReason.FORBIDDEN,
    )
    allowed, _ = await decide(perm, request, 7)
    check("materialized organization permission passes", allowed)

    ctx = GuardContext()
    with org_context(7):
        await member.evaluate_fn(request, ctx)
    check(
        "org_member records the resolved organization id",
        ctx.metadata.get("org_id") == 7,
        repr(ctx.metadata),
    )

    # ── Session user, claimed non-active organization ────────────────────
    allowed, _ = await decide(member, request, 9)
    check("member passes org_member in a claimed non-active organization", allowed)
    allowed, _ = await decide(billing, request, 9)
    check("roles for a claimed organization come from its own entry", allowed)
    allowed, denial = await decide(admin, request, 9)
    check(
        "a role held only in the active organization does not carry over",
        not allowed,
    )
    allowed, denial = await decide(perm, request, 9)
    check(
        "permissions are denied in a claimed non-active organization",
        not allowed and denial.reason is DenyReason.FORBIDDEN,
    )

    superuser = make_request(member_user(groups=["superuser"], org_permissions=[]))
    allowed, _ = await decide(perm, superuser, 9)
    check("a superuser passes a permission check in any member organization", allowed)

    # ── Non-member and anonymous ─────────────────────────────────────────
    allowed, denial = await decide(member, request, 404)
    check(
        "a non-member organization denies org_member",
        not allowed and denial.reason is DenyReason.FORBIDDEN,
    )
    allowed, _ = await decide(admin, request, 404)
    check("a non-member organization denies org_role", not allowed)
    allowed, _ = await decide(perm, request, 404)
    check("a non-member organization denies org_permission", not allowed)

    anon = make_request(AnonymousUser())
    for name, requirement in (
        ("org_member", member),
        ("org_role", admin),
        ("org_permission", perm),
    ):
        allowed, denial = await decide(requirement, anon, 7)
        check(
            f"anonymous is unauthenticated for {name}",
            not allowed and denial.reason is DenyReason.NOT_AUTHENTICATED,
        )
        allowed, _ = await decide(requirement, make_request(None), 7)
        check(f"a request with no user denies {name}", not allowed)

    # ── No organization context ──────────────────────────────────────────
    for name, requirement in (
        ("org_member", member),
        ("org_role", admin),
        ("org_permission", perm),
    ):
        allowed, denial = await decide(requirement, request, None)
        check(
            f"{name} denies with no organization context",
            not allowed and denial.reason is DenyReason.FORBIDDEN,
        )

    # Identity is checked before the organization, in all three requirements:
    # an anonymous caller with no organization resolved is told to
    # authenticate, not that it is forbidden. One situation, one deny reason —
    # a caller answered 403 here would read it as "you may not have this
    # organization" and go looking for an access problem, when the platform
    # does not yet know who they are.
    for name, requirement in (
        ("org_member", member),
        ("org_role", admin),
        ("org_permission", perm),
    ):
        allowed, denial = await decide(requirement, make_request(AnonymousUser()), None)
        check(
            f"anonymous with no organization context is unauthenticated for {name}",
            not allowed and denial.reason is DenyReason.NOT_AUTHENTICATED,
            str(denial.reason),
        )
        allowed, denial = await decide(requirement, make_request(None), None)
        check(
            f"and so is a request with no user at all for {name}",
            not allowed and denial.reason is DenyReason.NOT_AUTHENTICATED,
            str(denial.reason),
        )

    # A tenant of a different type is not an organization.
    ctx = GuardContext()
    with tenant_context(7, kind=TenantKind.TEAM):
        denial = await member.evaluate_fn(request, ctx)
    check("a non-organization tenant context denies org_member", denial is not None)

    # ── API-key principal ────────────────────────────────────────────────
    scoped = OrgPrincipal(
        org_id=7,
        user_id=1,
        scopes=frozenset({"read"}),
        via="api_key",
        org_roles=frozenset({"admin"}),
    )
    key_request = make_request(None, principal=scoped)
    allowed, _ = await decide(member, key_request, 7)
    check("api principal passes org_member for its own organization", allowed)
    allowed, _ = await decide(member, key_request, 9)
    check("api principal denies org_member elsewhere", not allowed)
    allowed, _ = await decide(admin, key_request, 7)
    check("api principal role comes from the principal", allowed)
    allowed, _ = await decide(billing, key_request, 7)
    check("api principal denies a role it does not carry", not allowed)
    allowed, denial = await decide(perm, key_request, 7)
    check(
        "a narrowly scoped key is denied a permission check",
        not allowed and denial.reason is DenyReason.FORBIDDEN,
    )

    # A key acts as its creator: the wildcard scope grants what the creator
    # holds in the organization, never more. A wildcard key used to pass every
    # permission check whoever had created it.
    wildcard = OrgPrincipal(
        org_id=7,
        user_id=1,
        scopes=frozenset({"*"}),
        via="api_key",
        org_permissions=frozenset({"change_project", "project.change_project"}),
    )
    allowed, _ = await decide(perm, make_request(None, principal=wildcard), 7)
    check(
        "a wildcard-scoped key passes a permission its creator holds",
        allowed,
    )
    powerless = OrgPrincipal(
        org_id=7, user_id=1, scopes=frozenset({"*"}), via="api_key"
    )
    allowed, _ = await decide(perm, make_request(None, principal=powerless), 7)
    check(
        "a wildcard-scoped key is denied a permission its creator lacks",
        not allowed,
    )
    org_owned = OrgPrincipal(
        org_id=7, user_id=None, scopes=frozenset({"*"}), via="api_key"
    )
    allowed, _ = await decide(perm, make_request(None, principal=org_owned), 7)
    check(
        "an organization-owned wildcard key passes no permission check",
        not allowed,
    )
    allowed, _ = await decide(perm, make_request(None, principal=wildcard), 9)
    check("a wildcard-scoped key is still pinned to its organization", not allowed)

    # The principal wins over an attached session, so a key never borrows the
    # session user's roles.
    both = make_request(member_user(), principal=scoped)
    allowed, _ = await decide(billing, both, 9)
    check("an api principal is not widened by an attached session", not allowed)

    # ── The handler's readers are the guard's decisions ──────────────────
    shapes = {
        "session user": request,
        "superuser": superuser,
        "anonymous": anon,
        "no user": make_request(None),
        "scoped key": key_request,
        "wildcard key": make_request(None, principal=wildcard),
        "key with a session attached": both,
    }
    mismatches: list[str] = []
    for shape, caller in shapes.items():
        for org_id in (7, 9, 404, None):
            for role in ("admin", "billing"):
                allowed, _ = await decide(Require.org_role(role), caller, org_id)
                if org_id is None:
                    held = role in request_org_roles(caller)
                else:
                    with org_context(org_id):
                        held = role in request_org_roles(caller)
                if held != allowed:
                    mismatches.append(f"{shape} org={org_id} role={role}")
            allowed, _ = await decide(perm, caller, org_id)
            if org_id is None:
                may = request_has_org_perm(caller, "change_project")
            else:
                with org_context(org_id):
                    may = request_has_org_perm(caller, "change_project")
            if may != allowed:
                mismatches.append(f"{shape} org={org_id} perm")
    check(
        "request_org_roles and request_has_org_perm answer exactly as the "
        "guards do, for every caller shape and organization",
        mismatches == [],
        repr(mismatches),
    )
    with org_context(9):
        check(
            "acting in a claimed organization, the session readers name the "
            "ACTIVE one's rights — the request readers name the claimed one's",
            request.user.org_roles == frozenset({"admin"})
            and request.user.has_org_perm("change_project")
            and request_org_roles(request) == frozenset({"billing"})
            and not request_has_org_perm(request, "change_project"),
            f"{request.user.org_roles} {request_org_roles(request)}",
        )


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
