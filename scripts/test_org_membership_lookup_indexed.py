"""A membership is found by id in the session's index, never by walking the list.

What was wrong. The session decode builds ``OrgSessionState.by_claim``, an
index of every membership under its slug and under its id, and the
organization resolver answers its claims from it. The three readers that ask
the same question by id on every organization-scoped request did not: the
guard's ``org_member`` and ``org_permission``, ``roles_in`` (which
``org_role`` calls for a claimed organization) and ``current_principal`` all
went through ``_member_entry``, a ``for`` loop over ``user.orgs``. A caller in
fifty organizations acting in the last of them paid fifty comparisons per
reader per request — ``org_member`` 467 → 1070 ns and ``current_principal``
1.25 → 2.53 µs from one membership to fifty, where the index answers in a
constant ~100 ns.

The fix. ``SessionUser.org_entry(org_id)`` is one ``by_claim`` lookup;
``User``, ``AnonymousUser`` and ``OrgPrincipal`` answer the same method, and
every reader calls it. Because the index also carries each membership under
its SLUG, an id that arrived as a string could land on the membership whose
slug spells it; the entry is accepted only when its id is the id asked for,
which is exactly the question the walk's ``entry.id == org_id`` asked.

What this proves. With the session's membership tuple replaced by one that
counts every iteration, the whole chain — ``org_member`` and ``org_role`` on a
claimed organization, ``org_permission`` on the active one, and
``current_principal`` — answers correctly while iterating the tuple ZERO
times; the walk this replaced iterates it once per reader. And over every id a
caller could name (each member id, a stranger's id, a string equal to a slug,
a string equal to an id, ``True``) ``org_entry`` returns exactly the entry the
old walk returned, including the first-wins answer for a session carrying two
entries under one id.

# hyper-test: unit
"""

import asyncio

from hyperdjango.auth.user import (
    AnonymousUser,
    MembershipEntry,
    OrgSessionState,
    SessionUser,
    User,
)
from hyperdjango.guard.types import GuardContext
from hyperdjango.orgs.context import current_principal, org_context
from hyperdjango.orgs.guard import org_member, org_permission, org_role
from hyperdjango.orgs.principal import OrgPrincipal
from hyperdjango.request import Request
from hyperdjango.testkit import check, finish, run_main

#: Memberships in the wide session; the claimed organization is the last.
WIDE = 50


class CountingTuple(tuple):
    """A membership tuple that counts how often anything walks it."""

    walks = 0

    def __iter__(self):
        CountingTuple.walks += 1
        return tuple.__iter__(self)


def _payload(n: int, *, slug_of: dict[int, str] | None = None) -> dict[str, object]:
    slugs = slug_of or {}
    return {
        "id": 7,
        "username": "wide",
        "groups": [],
        "permissions": [],
        "orgs": [
            MembershipEntry(
                id=i,
                slug=slugs.get(i, f"org-{i}"),
                name=f"Org {i}",
                default=i == 1,
                roles=frozenset({"member", "admin"}),
            ).to_session()
            for i in range(1, n + 1)
        ],
        "active_org_id": 1,
        "org_roles": ["member", "admin"],
        "org_permissions": ["organization.view", "view"],
    }


def _counted_user(n: int) -> SessionUser:
    """A session user whose decoded membership tuple counts its walks."""
    user = SessionUser(_payload(n))
    state = user._org_state()
    user._org = OrgSessionState(
        orgs=CountingTuple(state.orgs),
        roles=state.roles,
        permissions=state.permissions,
        by_claim=state.by_claim,
    )
    return user


def _walk(user, org_id) -> MembershipEntry | None:
    """The lookup this replaced, kept here as the reference answer."""
    for entry in user.orgs:
        if entry.id == org_id:
            return entry
    return None


async def _allowed(requirement, request: Request, org_id: int) -> bool:
    with org_context(org_id):
        return await requirement.evaluate_fn(request, GuardContext()) is None


async def test_the_chain_never_walks_the_memberships() -> None:
    user = _counted_user(WIDE)
    request = Request(method="GET", path="/")
    request.user = user
    CountingTuple.walks = 0

    check(
        "org_member admits the last of fifty memberships",
        await _allowed(org_member(), request, WIDE),
    )
    check(
        "org_role admits a role held in that claimed organization",
        await _allowed(org_role("admin"), request, WIDE),
    )
    check(
        "and refuses one not held there",
        not await _allowed(org_role("billing"), request, WIDE),
    )
    check(
        "org_member refuses an organization the caller is not in",
        not await _allowed(org_member(), request, WIDE + 1),
    )
    check(
        "org_permission admits a permission in the active organization",
        await _allowed(org_permission("organization.view"), request, 1),
    )
    with org_context(WIDE):
        principal = current_principal(request)
    check(
        "current_principal projects the claimed membership with its labels",
        principal is not None
        and principal.org_id == WIDE
        and principal.org_slug == f"org-{WIDE}"
        and principal.org_roles == frozenset({"member", "admin"}),
        repr(principal),
    )
    check(
        "and none of those readers walked the membership tuple",
        CountingTuple.walks == 0,
        f"walks={CountingTuple.walks}",
    )


def test_org_entry_answers_what_the_walk_answered() -> None:
    # Organization 3's slug is "5", which is ANOTHER organization's id spelled
    # as a string: the index holds both under distinct keys, and only the id
    # form may answer an id question.
    user = SessionUser(_payload(6, slug_of={3: "5"}))
    names: list[object] = [1, 3, 5, 6, 404, "5", "3", "org-3", True, 0, -1]
    for org_id in names:
        got = user.org_entry(org_id)
        want = _walk(user, org_id)
        check(
            f"org_entry({org_id!r}) is the walk's answer",
            got is want,
            f"got={got!r} want={want!r}",
        )

    duplicate = SessionUser(_payload(2))
    raw = duplicate._data["orgs"]
    raw.append({**raw[0], "slug": "second-under-one", "name": "Second"})
    got = duplicate.org_entry(1)
    check(
        "two entries under one id: the first one answers, as the walk's did",
        got is not None and got.slug == "org-1" and got is _walk(duplicate, 1),
        repr(got),
    )

    principal = OrgPrincipal(
        org_id=9,
        user_id=3,
        scopes=frozenset({"*"}),
        via="api_key",
        org_roles=frozenset({"admin"}),
    )
    own = principal.org_entry(9)
    check(
        "a principal answers with its one membership for its own organization",
        own is not None and own.id == 9 and own.roles == frozenset({"admin"}),
        repr(own),
    )
    check("and with none for another", principal.org_entry(10) is None)
    check(
        "an anonymous caller and a bare user row belong to no organization",
        AnonymousUser().org_entry(1) is None and User().org_entry(1) is None,
    )


async def run_tests() -> None:
    print("\n── The guard chain and the principal read the index ──")
    await test_the_chain_never_walks_the_memberships()

    print("\n── org_entry answers exactly what the walk answered ──")
    test_org_entry_answers_what_the_walk_answered()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
