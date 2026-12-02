"""The organization guard checks are compiled records: no cell, no message on allow.

What was wrong. ``Require.org_member()``, ``org_role(role)``,
``org_permission(codename)``, ``session()`` and ``org_scope(scope)`` returned
closures. On every organization-scoped request each one read its role,
codename or deny message out of CLOSURE CELLS shared by every thread serving
the route — ``org_role``'s freevars were ``('deny_message', 'role')`` — and
``org_role``/``org_permission`` formatted their denial message with an
f-string BEFORE deciding, so every allowed request built a string and threw
it away. A shared cell does not parallelise even when its contents are
immortal, and neither does the reference count of the closure the guard reads
as ``evaluate_fn`` on every call: the ``org_guard_chain`` scaling row read
2.5x at 24 threads, 41 % of the machine's control.

The fix. Each check is a frozen slotted record holding what it reads — the
role or codename and every message it could answer with, decided at
declaration — and an ``evaluate`` method. The record, the bound method and
the requirement are pinned; declarations are memoised on (factory, argument,
deny message), so re-declaring returns the one requirement already built and
what is pinned is bounded by what the program declares.

What this proves. Every evaluator the five factories hand the guard is a
method whose code reads no closure cell and contains no string-formatting
instruction at all (so the allow path cannot build a message); it, its record
and its requirement are immortal; declaring the same thing twice returns the
same requirement and a different deny message a different one; and the
decisions are unchanged — every allow and every denial, with its exact reason
and message (default and overridden), for a session member, a claimed
membership, a stranger, an anonymous caller and an API-key principal.

# hyper-test: unit
"""

import asyncio
import dis

from hyperdjango.auth.user import MembershipEntry, SessionUser
from hyperdjango.guard.types import DenyReason, GuardContext, GuardRequirement
from hyperdjango.immortal import is_immortal
from hyperdjango.orgs.context import org_context
from hyperdjango.orgs.guard import (
    org_member,
    org_permission,
    org_role,
    org_scope,
    session_caller,
)
from hyperdjango.orgs.principal import OrgPrincipal
from hyperdjango.request import Request
from hyperdjango.testkit import check, finish, run_main

_FORMATTING_OPS = frozenset({"FORMAT_SIMPLE", "FORMAT_WITH_SPEC", "BUILD_STRING"})


def _declared() -> dict[str, GuardRequirement]:
    return {
        "org_member": org_member(),
        "org_role": org_role("admin"),
        "org_permission": org_permission("organization.view"),
        "session": session_caller(),
        "org_scope": org_scope("orgs.read"),
    }


def _session_user() -> SessionUser:
    return SessionUser(
        {
            "id": 7,
            "username": "u",
            "groups": [],
            "permissions": [],
            "orgs": [
                MembershipEntry(
                    id=1,
                    slug="one",
                    name="One",
                    default=True,
                    roles=frozenset({"admin"}),
                ).to_session(),
                MembershipEntry(
                    id=2, slug="two", name="Two", roles=frozenset({"member"})
                ).to_session(),
            ],
            "active_org_id": 1,
            "org_roles": ["admin"],
            "org_permissions": ["organization.view"],
        }
    )


def _request(user=None, principal=None, key_valid: bool = False) -> Request:
    request = Request(method="GET", path="/")
    request.user = user
    request.api_principal = principal
    request.api_key_valid = key_valid
    return request


def _principal(
    org_id: int, roles: frozenset[str], scopes: frozenset[str]
) -> OrgPrincipal:
    return OrgPrincipal(
        org_id=org_id,
        user_id=7,
        scopes=scopes,
        via="api_key",
        org_roles=roles,
        org_permissions=frozenset({"organization.view"}),
        key_id=5,
    )


async def _decide(
    requirement: GuardRequirement, request: Request, org_id: int | None
) -> tuple[str, str] | None:
    ctx = GuardContext()
    if org_id is None:
        denial = await requirement.evaluate_fn(request, ctx)
    else:
        with org_context(org_id):
            denial = await requirement.evaluate_fn(request, ctx)
    return None if denial is None else (denial.reason.value, denial.message)


def test_the_evaluators_are_compiled() -> None:
    for label, requirement in _declared().items():
        fn = requirement.evaluate_fn
        code = fn.__func__.__code__
        check(f"{label}: the evaluator reads no closure cell", code.co_freevars == ())
        ops = {ins.opname for ins in dis.get_instructions(code)}
        check(
            f"{label}: the evaluator formats no string, so allowing builds no message",
            not (ops & _FORMATTING_OPS),
            str(sorted(ops & _FORMATTING_OPS)),
        )
        check(
            f"{label}: the requirement, its bound evaluator and its record are pinned",
            is_immortal(requirement) and is_immortal(fn) and is_immortal(fn.__self__),
        )


def test_declarations_are_memoised() -> None:
    first, again = _declared(), _declared()
    for label in first:
        check(
            f"{label}: declaring it again returns the requirement already built",
            first[label] is again[label],
        )
    check(
        "a different argument is a different requirement",
        org_role("admin") is not org_role("owner"),
    )
    check(
        "and so is a different deny message",
        org_role("admin") is not org_role("admin", deny_message="nope"),
    )
    check(
        "names are what they were",
        [r.name for r in first.values()]
        == [
            "org_member",
            "org_role:admin",
            "org_permission:organization.view",
            "session",
            "org_scope:orgs.read",
        ],
    )


async def test_decisions_are_unchanged() -> None:
    user = _session_user()
    member = _request(user=user)
    anonymous = _request(user=None)
    key = _principal(1, frozenset({"admin"}), frozenset({"*"}))
    keyed = _request(user=key, principal=key, key_valid=True)
    narrow = _principal(1, frozenset({"member"}), frozenset({"orgs.members"}))
    narrow_req = _request(user=narrow, principal=narrow, key_valid=True)

    auth = ("not_authenticated", "Authentication required")
    no_org = ("forbidden", "Organization required")
    not_member = ("forbidden", "Not a member of this organization")
    lacks_admin = ("forbidden", "Requires admin role in this organization")
    lacks_perm = (
        "forbidden",
        "Requires 'organization.view' permission in this organization",
    )

    cases: list[tuple[str, GuardRequirement, Request, int | None, object]] = [
        ("member allowed in the active org", org_member(), member, 1, None),
        ("member allowed in a claimed org", org_member(), member, 2, None),
        ("member refused in a stranger's org", org_member(), member, 3, not_member),
        ("member refused with no org", org_member(), member, None, no_org),
        ("member: anonymous is 401", org_member(), anonymous, 1, auth),
        ("member: key in its org", org_member(), keyed, 1, None),
        ("member: key in another org", org_member(), keyed, 2, not_member),
        ("role allowed in the active org", org_role("admin"), member, 1, None),
        ("role refused in the claimed org", org_role("admin"), member, 2, lacks_admin),
        (
            "role allowed by the claimed org's own roles",
            org_role("member"),
            member,
            2,
            None,
        ),
        ("role: anonymous is 401", org_role("admin"), anonymous, 1, auth),
        ("role: no org", org_role("admin"), member, None, no_org),
        ("role: key holding it", org_role("admin"), keyed, 1, None),
        ("role: key lacking it", org_role("admin"), narrow_req, 1, lacks_admin),
        ("role: key in another org", org_role("admin"), keyed, 2, lacks_admin),
        (
            "role: overridden message",
            org_role("admin", deny_message="custom"),
            member,
            2,
            ("forbidden", "custom"),
        ),
        (
            "role: overridden message with no org",
            org_role("admin", deny_message="custom"),
            member,
            None,
            ("forbidden", "custom"),
        ),
        (
            "perm allowed in the active org",
            org_permission("organization.view"),
            member,
            1,
            None,
        ),
        (
            "perm refused in a claimed org",
            org_permission("organization.view"),
            member,
            2,
            lacks_perm,
        ),
        (
            "perm refused to a stranger",
            org_permission("organization.view"),
            member,
            3,
            not_member,
        ),
        (
            "perm: anonymous is 401",
            org_permission("organization.view"),
            anonymous,
            1,
            auth,
        ),
        (
            "perm: key granted by its scopes",
            org_permission("organization.view"),
            keyed,
            1,
            None,
        ),
        (
            "perm: key whose scopes do not grant it",
            org_permission("organization.view"),
            narrow_req,
            1,
            lacks_perm,
        ),
        ("session: a session caller", session_caller(), member, None, None),
        (
            "session: a key is refused",
            session_caller(),
            keyed,
            None,
            ("forbidden", "Sessions are not issued to API keys; sign in to do this."),
        ),
        ("session: anonymous is 401", session_caller(), anonymous, None, auth),
        ("scope: a session caller passes", org_scope("orgs.read"), member, None, None),
        ("scope: a wildcard key passes", org_scope("orgs.read"), keyed, None, None),
        (
            "scope: a key without it",
            org_scope("orgs.read"),
            narrow_req,
            None,
            ("forbidden", "This API key's scopes do not include 'orgs.read'"),
        ),
    ]
    for label, requirement, request, org_id, want in cases:
        got = await _decide(requirement, request, org_id)
        check(label, got == want, f"got={got!r} want={want!r}")

    ctx = GuardContext()
    with org_context(2):
        await org_member().evaluate_fn(member, ctx)
    check(
        "org_member still records the organization for later requirements",
        ctx.metadata.get("org_id") == 2,
        str(ctx.metadata),
    )
    check(
        "a denial reason is still the enum the guard counts",
        DenyReason("forbidden") is DenyReason.FORBIDDEN,
    )


def main() -> bool:
    print("\n── Compiled ──")
    test_the_evaluators_are_compiled()
    print("\n── Memoised ──")
    test_declarations_are_memoised()
    print("\n── Decisions ──")
    asyncio.run(test_decisions_are_unchanged())
    return finish()


if __name__ == "__main__":
    run_main(main)
