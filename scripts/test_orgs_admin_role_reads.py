#!/usr/bin/env python3
"""The organization admin's role reads cost a page, not an organization.

Two admin surfaces show who holds which role inside one organization, and both
read the whole organization to do it. The membership changelist, filtered to
an organization, loaded every role grant the organization carries (and each
grant's group row) to fill the roles column of a page that shows a few dozen
members. The roles page loaded every membership, every role grant and then
every member's username to render one table. Neither is wrong on a test
database; each made one staff page load cost the organization's size, which
for a large organization is a request spending its memory and its connection
on rows it never shows.

Now the changelist's read is one statement grouped per user in SQL
(``array_agg`` of the user's roles, ``GROUP BY user_id``) and stops at
``REQUEST_MAX_LIMIT`` users, saying where it stopped: a member past that point
is shown as unknown, never as holding nothing. The roles page is a keyset walk
of the roster — one page of members with their roles, one page of active
owners, the member count per status from a ``GROUP BY`` — with a link to the
next page, and the owner-column check asks the database directly when the
owner list is cut.

What this proves:

- the changelist read is one statement, returns every role of every user up
  to the ceiling (a user's roles are never split across it), names the last
  user it answers for, and answers for everybody when the organization fits;
- the roles page costs the same number of statements for a three-member and a
  twelve-member organization;
- walking its pages visits every member exactly once, each with the roles the
  organization conferred, and the last page has no next link;
- the per-status counts are the organization's, whatever page is shown;
- a cut owner list is marked as cut, and the owner column is still judged
  correctly for an owner past the cut — and a column naming a non-owner is
  still reported;
- the rendered page carries the "more" link and the "and more" marker exactly
  when there is more.

# hyper-test: db_isolated
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs.admin import _role_holders, _roles_html, _roles_in_org
from hyperdjango.orgs.models import Organization, drop_org_tables, ensure_org_tables
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.service import OrgService, ensure_org_roles
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)

DB_URL = isolated_database_url()
POLICY = OrgPolicy(
    membership=MembershipMode.MULTI, signup=SignupMode.OPEN, direct_add=True
)


@dataclass(slots=True)
class Statements:
    """Every statement sent while ``on``, seen through ``execute_wrapper``."""

    on: bool = False
    seen: list[str] = field(default_factory=list)

    def record(self, execute, sql, params):
        if self.on:
            self.seen.append(" ".join(sql.split()))
        return execute(sql, params)


async def count_statements[T](
    db: Database, call: Callable[[], Awaitable[T]]
) -> tuple[int, T]:
    counter = Statements()
    counter.on = True
    with db.execute_wrapper(counter.record):
        result = await call()
    return len(counter.seen), result


_made = 0


async def _user(prefix: str) -> User:
    global _made
    _made += 1
    name = f"{prefix}{_made:03d}"
    return await User.objects.create(
        username=name, email=f"{name}@example.test", password_hash="x"
    )


async def _org_with(
    service: OrgService, slug: str, members: int
) -> tuple[Organization, User, list[User]]:
    owner = await _user(f"{slug}-own")
    org = await service.create_org(owner, slug)
    added: list[User] = []
    for index in range(members):
        user = await _user(f"{slug}-m")
        roles = ("member", "billing") if index % 2 else ("member",)
        await service.add_member(owner, org, user, roles=roles)
        added.append(user)
    return org, owner, added


async def _changelist_read(db: Database, service: OrgService) -> None:
    print("\n── the changelist's role read ──")
    org, owner, added = await _org_with(service, "cl", 5)
    everyone = sorted([owner, *added], key=lambda u: u.id)

    statements, whole = await count_statements(
        db, lambda: _roles_in_org(service, org.id)
    )
    check("it is one statement", statements == 1, str(statements))
    check(
        "that answers for every member when the organization fits",
        whole.through is None and all(whole.known(u.id) for u in everyone),
        str(whole),
    )
    check(
        "with each member's complete set of roles",
        whole.roles[owner.id] == ("owner",)
        and whole.roles[added[0].id] == ("member",)
        and whole.roles[added[1].id] == ("billing", "member"),
        str(whole.roles),
    )

    with override_setting("REQUEST_MAX_LIMIT", 3):
        cut = await _roles_in_org(service, org.id)
    first_three = [u.id for u in everyone[:3]]
    check(
        "past the ceiling it stops after that many users, in user-id order",
        sorted(cut.roles) == first_three and cut.through == first_three[-1],
        str(cut),
    )
    check(
        "a user it reached keeps every role — a user is never split",
        all(cut.roles[uid] == whole.roles[uid] for uid in first_three),
        str(cut.roles),
    )
    check(
        "and a user past it is unknown, not a user with no roles",
        not cut.known(everyone[3].id) and cut.known(everyone[2].id),
        str(cut.through),
    )


async def _roles_page(db: Database, service: OrgService) -> None:
    print("\n── the roles page ──")
    small, _, _ = await _org_with(service, "rp-small", 2)
    large, owner, added = await _org_with(service, "rp-large", 11)
    await service.suspend_member(owner, large, added[-1])

    small_cost, _ = await count_statements(db, lambda: _role_holders(service, small))
    large_cost, first = await count_statements(
        db, lambda: _role_holders(service, large)
    )
    check(
        f"the same statements serve 3 members and 12 ({small_cost} vs {large_cost})",
        small_cost == large_cost,
        f"{small_cost} vs {large_cost}",
    )
    check(
        "the counts are the organization's, by status",
        first.counts == {"active": 11, "suspended": 1},
        str(first.counts),
    )
    check(
        "the owner is listed and the owner column agrees",
        [e.user_id for e in first.owners] == [owner.id]
        and not first.more_owners
        and first.column_is_owner,
        str(first.owners),
    )

    print("\n── walking the pages ──")
    seen: dict[int, tuple[str, ...]] = {}
    pages = 0
    cursor: str | None = None
    with override_setting("REQUEST_MAX_LIMIT", 5):
        while True:
            page = await _role_holders(service, large, cursor=cursor)
            pages += 1
            check(
                f"page {pages} holds at most the ceiling",
                len(page.members) <= 5,
                str(len(page.members)),
            )
            for entry in page.members:
                check(
                    f"member {entry.user_id} appears once",
                    entry.user_id not in seen,
                    str(sorted(seen)),
                )
                seen[entry.user_id] = entry.roles
            if page.next_cursor is None:
                last = page
                break
            cursor = page.next_cursor
    expected = {owner.id, *(u.id for u in added)}
    check(
        "every member is visited, across pages",
        set(seen) == expected and pages == 3,
        f"pages={pages} missing={sorted(expected - set(seen))}",
    )
    check(
        "each with the roles the organization conferred",
        seen[owner.id] == ("owner",)
        and seen[added[0].id] == ("member",)
        and seen[added[1].id] == ("billing", "member"),
        str({uid: seen[uid] for uid in (owner.id, added[0].id, added[1].id)}),
    )
    html = _roles_html([large], large, last)
    check(
        "the last page renders no next link",
        "More members" not in html and "and more" not in html,
        html[-300:],
    )

    print("\n── a cut owner list ──")
    for user in added[:4]:
        await service.set_roles(owner, large, user, ("owner",))
    column_owner = added[3]
    # The page reads the owner column off the record it is handed; these two
    # copies name a different user there and are never saved.
    moved = await Organization.objects.filter(id=large.id).first()
    # authority-write: an unsaved in-memory copy, read by the page and discarded
    moved.owner_user_id = column_owner.id
    elsewhere = await Organization.objects.filter(id=large.id).first()
    # authority-write: an unsaved in-memory copy, read by the page and discarded
    elsewhere.owner_user_id = added[5].id
    with override_setting("REQUEST_MAX_LIMIT", 2):
        cut = await _role_holders(service, moved)
        stranger = await _role_holders(service, elsewhere)
    check(
        "the owner list stops at the page and says so",
        len(cut.owners) == 2 and cut.more_owners,
        str([e.user_id for e in cut.owners]),
    )
    check(
        "an owner past the cut still counts as the column's owner",
        column_owner.id not in {e.user_id for e in cut.owners} and cut.column_is_owner,
        str(cut),
    )
    check(
        "and a column naming somebody who owns nothing is still reported",
        not stranger.column_is_owner,
        str(stranger.column_is_owner),
    )
    html = _roles_html([large], moved, cut)
    check(
        "the page links to the next members and marks the owner list as cut",
        "More members" in html and "and more" in html,
        html[-400:],
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    engine = MeterEngine(db)
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await engine.ensure_tables()
        await ensure_org_roles(db)
        service = OrgService(db, POLICY, engine=engine)
        await _changelist_read(db, service)
        await _roles_page(db, service)
    finally:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
