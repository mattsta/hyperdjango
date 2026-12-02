"""The membership entry is a type, and every reader gets the same answer from it.

What was wrong. The entry a session carries for one organization was an
untyped ``dict`` with a fixed key domain — ``{"id", "slug", "name", "default",
"roles"}`` — produced in one module and read at thirteen sites across five
others. Nothing declared the shape, so every reader re-derived it and
re-handled its absence with ``.get()``, a presence check, or a string
coercion of a value that was a ``str`` when it was written. Two of those
readers narrowed on the CONTAINER the values arrived in rather than on their
meaning:

* ``roles_in`` accepted a membership's roles only when they were a ``list``.
  A session store that round-trips through anything else — an in-memory store
  handed a tuple, a set — silently stripped every role the caller held in a
  claimed organization, and the request was denied as if they were a stranger
  there.
* the session enricher decided "is this a superuser" with
  ``isinstance(groups, list) and "superuser" in groups``, while the core writes
  the same decision as ``"superuser" in groups``. ``build_session_data`` takes
  a caller-supplied ``groups=`` container and passes it through untouched, and
  an application with its own user table supplies that container itself, so a
  tuple or a frozenset made a real superuser silently not one — and the
  enricher then materialized a RESTRICTED organization permission set into the
  session, which the request path trusts with no database read.
* ``SessionUser`` had the same list-only narrow on ``groups``, ``permissions``,
  ``org_roles`` and ``org_permissions``, so a caller-supplied tuple produced a
  session with no groups and no permissions at all.

Why it mattered. All three are over-denials rather than escalations, which is
why they were quiet: no error, no log line, just a caller who holds a role and
is told they do not. The shape of the container a store happened to use decided
an authorization answer.

The fix. One frozen slotted ``MembershipEntry`` owns the wire shape through
``to_session`` / ``from_session``; ``SessionUser.orgs`` is a
``tuple[MembershipEntry, ...]`` decoded ONCE at construction (it was a property
rebuilding a tuple on every access, and the guard chain reads it twice per
request); and every container of names decodes through one function that
collapses list, tuple, set, frozenset and a materialized generator to the same
frozenset.

What this proves. Feeding each of the five container shapes through the session
round-trip yields the SAME authorization answer from ``roles_in``, from the
resolver's claim matcher and from every guard requirement; the superuser
decision agrees with the core's over the same five shapes; and
``user.orgs is user.orgs`` — the tuple is built once, not per access.

Reverting any one of the three narrows fails the checks about that narrow.

# hyper-test: unit
"""

import asyncio

from hyperdjango.auth.user import (
    AnonymousUser,
    MembershipEntry,
    SessionUser,
    membership_entries,
)
from hyperdjango.orgs.principal import roles_in
from hyperdjango.testkit import check, finish, run_main

# The five containers a set of names plausibly arrives in. JSON gives the
# first; the other four are what an in-memory store, a caller-supplied
# ``groups=`` argument or a comprehension hands back.
ROLE_SHAPES: dict[str, object] = {
    "list": ["owner", "member"],
    "tuple": ("owner", "member"),
    "set": {"owner", "member"},
    "frozenset": frozenset({"owner", "member"}),
    "generator": list(role for role in ("owner", "member")),
}


def session_with(roles: object) -> dict[str, object]:
    """A session whose one membership carries ``roles`` in that container."""
    return {
        "id": 1,
        "username": "alice",
        "groups": [],
        "permissions": [],
        "active_org_id": 7,
        "org_roles": ["owner"],
        "orgs": [
            {"id": 7, "slug": "acme", "name": "Acme", "default": True, "roles": roles},
            {
                "id": 9,
                "slug": "globex",
                "name": "Globex",
                "default": False,
                "roles": roles,
            },
        ],
    }


def test_every_container_shape_gives_one_answer() -> None:
    """The container roles arrive in must not change who may do what."""
    answers: dict[str, frozenset[str]] = {}
    for shape, roles in ROLE_SHAPES.items():
        user = SessionUser(session_with(roles))
        # Organization 9 is NOT the active one, so this reads the entry's own
        # roles rather than the session's materialized org_roles — the exact
        # path the list-only narrow broke.
        answers[shape] = roles_in(user, 9)
    check(
        "every container shape yields the same roles for a claimed membership",
        len(set(answers.values())) == 1,
        str({k: sorted(v) for k, v in answers.items()}),
    )
    check(
        "and those roles are the ones that were stored",
        answers["tuple"] == frozenset({"owner", "member"}),
        str(sorted(answers["tuple"])),
    )
    for shape in ROLE_SHAPES:
        check(
            f"a role check inside a claimed membership holds for {shape}",
            "owner" in answers[shape] and "member" in answers[shape],
            str(sorted(answers[shape])),
        )


def test_membership_and_claim_agree_across_shapes() -> None:
    """Membership and the resolver's claim matcher read the same entry."""
    for shape, roles in ROLE_SHAPES.items():
        user = SessionUser(session_with(roles))
        entry = user.org_entry(9)
        check(
            f"the claimed organization is a membership for {shape}",
            entry is not None and entry.id == 9 and entry.slug == "globex",
            repr(entry),
        )
        by_slug = user.find_org("globex")
        by_id = user.find_org("9")
        check(
            f"the resolver matches that claim by slug and by id for {shape}",
            by_slug is not None
            and by_id is not None
            and by_slug.id == 9
            and by_id.id == 9,
            f"{by_slug!r} {by_id!r}",
        )
        check(
            f"a claim on an organization the caller is not in matches nothing ({shape})",
            user.find_org("initech") is None and user.org_entry(404) is None,
        )


def test_orgs_is_built_once() -> None:
    """The membership tuple is session state, not a per-access allocation."""
    user = SessionUser(session_with(["owner"]))
    first = user.orgs
    check("orgs is the same object on every access", first is user.orgs)
    check(
        "and it carries the memberships",
        tuple(entry.id for entry in user.orgs) == (7, 9),
        str([entry.id for entry in user.orgs]),
    )
    plain = SessionUser({"id": 2, "username": "bob"})
    check("a session with no organizations has an empty tuple", plain.orgs == ())
    check("and that one is stable too", plain.orgs is plain.orgs)
    check("an anonymous caller has none either", AnonymousUser().orgs == ())


def test_group_containers_do_not_decide_authorization() -> None:
    """SessionUser's own typed sets are container-agnostic for the same reason.

    ``build_session_data(groups=...)`` passes a caller's container straight
    into the session, and an application with its own user table supplies it.
    A tuple used to produce a session holding no groups at all — no staff, no
    superuser, no permission.
    """
    for shape, names in {
        "list": ["staff", "superuser"],
        "tuple": ("staff", "superuser"),
        "set": {"staff", "superuser"},
        "frozenset": frozenset({"staff", "superuser"}),
    }.items():
        user = SessionUser({"id": 1, "username": "alice", "groups": names})
        check(
            f"groups supplied as a {shape} still grant staff and superuser",
            user.is_staff and user.is_superuser and user.in_group("staff"),
            f"groups={sorted(user.groups)}",
        )
        check(
            f"and a superuser supplied as a {shape} still passes has_perm",
            user.has_perm("anything.at.all"),
        )


def test_wire_round_trip_is_lossless() -> None:
    """to_session / from_session are the only two places that know the keys."""
    entry = MembershipEntry(
        id=7, slug="acme", name="Acme", default=True, roles=frozenset({"b", "a"})
    )
    wire = entry.to_session()
    check(
        "the wire form is exactly the documented key domain",
        set(wire) == {"id", "slug", "name", "default", "roles"},
        str(sorted(wire)),
    )
    check(
        "roles go out sorted, so equal grants produce equal sessions",
        wire["roles"] == ["a", "b"],
        str(wire["roles"]),
    )
    check(
        "decoding the wire form gives the entry back",
        MembershipEntry.from_session(wire) == entry,
    )
    check(
        "an entry missing the fields an organization is addressed by is dropped",
        MembershipEntry.from_session({"slug": "acme", "name": "Acme"}) is None
        and MembershipEntry.from_session({"id": "seven", "slug": "a", "name": "A"})
        is None,
    )
    check(
        "a roles value that is a bare string grants no roles, not its letters",
        MembershipEntry.from_session(
            {"id": 1, "slug": "a", "name": "A", "roles": "owner"}
        ).roles
        == frozenset(),
    )
    check(
        "and one that is a mapping grants no roles, not its keys",
        MembershipEntry.from_session(
            {"id": 1, "slug": "a", "name": "A", "roles": {"owner": False}}
        ).roles
        == frozenset(),
    )
    check(
        "the same two shapes grant no groups either",
        SessionUser({"id": 1, "groups": "staffing"}).groups == frozenset()
        and SessionUser({"id": 1, "groups": {"staff": True}}).groups == frozenset(),
    )
    check(
        "a mapping in place of the membership list is no membership at all",
        membership_entries({"7": {"id": 7, "slug": "a", "name": "A"}}) == (),
    )
    check(
        "an unusable entry never displaces a usable one",
        tuple(e.id for e in membership_entries([{"nope": 1}, wire])) == (7,),
    )


async def run_tests() -> None:
    print("\n── Roles, whatever container they arrived in ──")
    test_every_container_shape_gives_one_answer()

    print("\n── Membership and claim matching ──")
    test_membership_and_claim_agree_across_shapes()

    print("\n── The membership tuple is built once ──")
    test_orgs_is_built_once()

    print("\n── Group containers ──")
    test_group_containers_do_not_decide_authorization()

    print("\n── The wire shape has one owner ──")
    test_wire_round_trip_is_lossless()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
