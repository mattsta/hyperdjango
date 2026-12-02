"""The roster names people, filters and searches, and is a public API.

What was wrong. ``GET /orgs/{slug}/members`` returned ``user_id, org_id,
state, is_default, joined_at, roles`` — nobody's name — with no state or
role filter and no search, so every application re-derived its roster from
the layer's private helpers: org_saas imported the router's
``_roles_by_member``, hyperticket imported ``principal._roles_in`` and wrote
its own ``role_holders`` over the membership table, and multi_tenant read
``Membership`` rows directly to sign members out.

What the fix is. ``hyperdjango.orgs.roster`` is the one implementation:
``roster`` (a keyset page with username, email, display name, state, join
time and the roles the organization conferred; ``state``/``role`` filters and
a username-or-email prefix search, all in SQL), ``member_roles`` and
``role_holders``, exposed on ``OrgService`` and served by the route, which
shows addresses — and lets the search match them — only to a caller who may
add members. ``roles_in`` is public. The services use these.

What this proves: the route names every member; ``?role=``, ``?state=`` and
``?q=`` narrow it; an address is shown to the owner and hidden from a plain
member, whose search cannot match one; an unknown role and an unknown state
are 400s naming the parameter; ``?cursor=`` pages without repeating a member,
and a bad cursor is refused even where a role nobody holds makes the page
empty before any read;
``role_holders`` counts active holders only; ``active_members`` names exactly the active members (with active accounts) among the ids asked, in one statement, refusing more than a page; the roster costs the same
statements for 4 members and for 44; no shipped service imports a private
organization helper.

# hyper-test: db_isolated
"""

import asyncio
import re
import sys
from pathlib import Path

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User
from hyperdjango.keyset import CursorRefusal, CursorRefused
from hyperdjango.orgs.models import MembershipState
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.orgs.roles import register_org_role
from hyperdjango.orgs.roster import ROSTER_MAX_PAGE, RosterQueryError
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _orgs_surface_app import (  # noqa: E402
    build_surface,
    close_database,
    counted,
    open_database,
)
from _treescan import shipped  # noqa: E402

DB_URL = isolated_database_url()
POLICY = OrgPolicy(require_org=False, direct_add=True)
UNHELD_ROLE = "auditor_unheld"
REPO = Path(__file__).resolve().parent.parent
PRIVATE_IMPORT = re.compile(r"from hyperdjango\.orgs\.[a-z_]+ import [^\n]*\b_[a-z]\w*")


async def person(username: str, email: str, first: str = "", last: str = "") -> User:
    return await User.objects.create(
        username=username,
        email=email,
        password_hash="x",
        first_name=first,
        last_name=last,
    )


async def run_tests() -> None:
    db = await open_database(DB_URL)
    try:
        surface = build_surface(db, POLICY)
        service = surface.service
        owner = await person("olga", "boss@corp.test", "Olga", "Owner")
        adam = await person("adam", "zed@corp.test", "Adam", "Admin")
        mia = await person("mia", "mia@corp.test")
        bill = await person("bill", "bill@corp.test", "Bill", "Payer")
        org = await service.create_org(owner, "rostered", "Rostered")
        await service.add_member(owner, org, adam, roles=("admin",))
        await service.add_member(owner, org, mia)
        await service.add_member(owner, org, bill, roles=("billing",))
        await service.suspend_member(owner, org, bill)

        print("\n── The roster names people ──")
        owner_client = surface.client(owner.username)
        resp = owner_client.get("/api/orgs/rostered/members")
        rows = {row["username"]: row for row in resp.json()["results"]}
        check(
            "every member is listed by name",
            resp.status == 200 and set(rows) == {"olga", "adam", "mia", "bill"},
            resp.text()[:300],
        )
        check(
            "with a display name built from the account",
            rows["adam"]["display_name"] == "Adam Admin"
            and rows["mia"]["display_name"] == "mia",
        )
        check(
            "and the roles the organization conferred",
            rows["olga"]["roles"] == ["owner"] and rows["adam"]["roles"] == ["admin"],
        )
        check("the owner is shown addresses", rows["adam"]["email"] == "zed@corp.test")

        print("\n── Filters and search ──")
        resp = owner_client.get("/api/orgs/rostered/members?role=admin")
        check(
            "?role=admin lists only the admin",
            [r["username"] for r in resp.json()["results"]] == ["adam"],
            resp.text()[:200],
        )
        resp = owner_client.get("/api/orgs/rostered/members?state=suspended")
        check(
            "?state=suspended lists only the suspended member",
            [r["username"] for r in resp.json()["results"]] == ["bill"],
        )
        resp = owner_client.get("/api/orgs/rostered/members?q=MI")
        check(
            "?q= matches a username prefix, case-insensitively",
            [r["username"] for r in resp.json()["results"]] == ["mia"],
        )
        resp = owner_client.get("/api/orgs/rostered/members?q=zed")
        check(
            "the owner's search matches an email prefix",
            [r["username"] for r in resp.json()["results"]] == ["adam"],
        )
        resp = owner_client.get("/api/orgs/rostered/members?q=%25")
        check(
            "a LIKE wildcard in the search matches literally",
            resp.status == 200 and resp.json()["results"] == [],
        )
        resp = owner_client.get("/api/orgs/rostered/members?role=wizard")
        check(
            "an unknown role is a 400 naming it",
            resp.status == 400 and "role" in resp.text(),
            resp.text(),
        )
        resp = owner_client.get("/api/orgs/rostered/members?state=gone")
        check(
            "an unknown state is a 400 naming it",
            resp.status == 400 and "state" in resp.json().get("errors", {}),
            resp.text(),
        )

        print("\n── A member is shown names, not addresses ──")
        mia_client = surface.client(mia.username)
        resp = mia_client.get("/api/orgs/rostered/members")
        check(
            "a plain member sees the roster without addresses",
            resp.status == 200
            and all(row["email"] == "" for row in resp.json()["results"]),
            resp.text()[:300],
        )
        resp = mia_client.get("/api/orgs/rostered/members?q=zed")
        check(
            "and cannot find anyone by an address prefix",
            resp.json()["results"] == [],
        )

        print("\n── Keyset pages ──")
        first = owner_client.get("/api/orgs/rostered/members?limit=2").json()
        second = owner_client.get(
            f"/api/orgs/rostered/members?limit=2&cursor={first['next_cursor']}"
        ).json()
        seen = [r["user_id"] for r in first["results"] + second["results"]]
        check(
            "two pages of two cover the four members once each, in id order, "
            "and the second says it is the last",
            seen == sorted({owner.id, adam.id, mia.id, bill.id})
            and isinstance(first["next_cursor"], str)
            and second["next_cursor"] is None,
            f"{first} {second}",
        )

        print("\n── A role nobody holds still checks the cursor ──")
        # A catalogued role with no group yet: the roster knows the page is
        # empty before it reads, and must still refuse a bad cursor.
        register_org_role(UNHELD_ROLE, rank=15)
        empty = await service.roster(org, role=UNHELD_ROLE)
        check("a role nobody holds lists nobody", empty.items == [])
        refusal: CursorRefusal | None = None
        try:
            await service.roster(org, role=UNHELD_ROLE, cursor="not-a-cursor")
        except CursorRefused as exc:
            refusal = exc.reason
        check(
            "and a bad cursor on that path is refused, not answered empty",
            refusal is CursorRefusal.MALFORMED,
            repr(refusal),
        )
        resp = owner_client.get(
            f"/api/orgs/rostered/members?role={UNHELD_ROLE}&cursor=not-a-cursor"
        )
        check(
            "the route answers it the 400 naming cursor",
            resp.status == 400 and "cursor" in resp.json()["detail"],
            resp.text(),
        )
        unheld = await service.roster(
            org, role=UNHELD_ROLE, cursor=first["next_cursor"]
        )
        check(
            "while this roster's own cursor passes to the empty page",
            unheld.items == [] and unheld.next_cursor is None,
        )

        print("\n── role_holders counts active holders ──")
        check(
            "the admin holds admin",
            await service.role_holders(org, "admin") == {adam.id},
        )
        check(
            "a suspended billing member holds nothing",
            await service.role_holders(org, "billing") == set(),
        )

        print("\n── active_members answers the membership question ──")
        stranger = await person("stan", "stan@elsewhere.test")
        asked = [owner.id, adam.id, mia.id, bill.id, stranger.id, mia.id]
        check(
            "active members are named; a suspended member and a stranger are not",
            await service.active_members(org, asked) == {owner.id, adam.id, mia.id},
        )
        check("no ids asks nothing", await service.active_members(org, []) == set())
        checker = PermissionChecker(db)
        await checker.set_active(mia.id, False)
        check(
            "a deactivated account is not an active member, whatever its "
            "membership row says (nobody to page or to act as)",
            await service.active_members(org, asked) == {owner.id, adam.id},
        )
        await checker.set_active(mia.id, True)
        refused = ""
        try:
            await service.active_members(org, list(range(1, ROSTER_MAX_PAGE + 2)))
        except RosterQueryError as exc:
            refused = exc.field
        check(
            "more ids than a roster page is refused naming the parameter",
            refused == "user_ids",
            refused,
        )
        one_n, _ = await counted(lambda: service.active_members(org, [owner.id]))
        many_n, _ = await counted(lambda: service.active_members(org, asked))
        check(
            "one id and six cost the same one statement",
            one_n == many_n == 1,
            f"{one_n} vs {many_n}",
        )

        print("\n── The cost does not grow with the organization ──")
        small_n, small = await counted(lambda: service.roster(org, limit=50))
        for n in range(40):
            extra = await person(f"extra{n:02d}", f"extra{n:02d}@corp.test")
            await service.add_member(owner, org, extra, roles=("admin",))
        large_n, large = await counted(lambda: service.roster(org, limit=50))
        filtered_n, _page = await counted(
            lambda: service.roster(
                org,
                role="admin",
                state=MembershipState.ACTIVE,
                search="extra",
                limit=50,
            )
        )
        check(
            "4 members and 44 cost the same statements",
            small_n == large_n and len(small.items) == 4 and len(large.items) == 44,
            f"{small_n} vs {large_n}",
        )
        check(
            "a filtered, searched page is bounded the same way",
            filtered_n <= large_n + 1,
            f"{filtered_n} vs {large_n}",
        )

        print("\n── No service imports a private organization helper ──")
        offenders = []
        for path in sorted(shipped((REPO / "services"), "*.py")):
            if PRIVATE_IMPORT.search(path.read_text(encoding="utf-8")):
                offenders.append(str(path.relative_to(REPO)))
        check("no private orgs import in services/", offenders == [], str(offenders))
        surface.close()
    finally:
        await close_database(db)


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
