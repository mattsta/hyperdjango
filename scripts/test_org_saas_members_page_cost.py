# hyper-test: db_isolated
"""What the org_saas members page costs as the organization grows.

``GET /members`` renders the roster: every member, their state, and the roles
the organization conferred on them. Building it, ``_members_of`` loaded the
membership rows and then asked ``PermissionChecker`` twice per row — once for
the grants carried by the organization's tenant id, once for the site-wide
ones that have to be subtracted, because a global auditor is not somebody's
organization admin. Two statements a member, plus the two the page issues
anyway: a thirty-member organization cost sixty-two statements to render, a
two-hundred-member one four hundred and two, each a round trip on a pooled
connection the page holds for the whole fan-out. The JSON roster had exactly
this shape and was fixed by reading the roles for the whole page in one pair
of queries over ``UserGroup``; the HTML page, which is the surface an
administrator actually opens, kept the loop.

It now calls that same batched helper, so the cost is set by the page rather
than by how large the organization has grown.

What this proves: the statements a one-member roster issues and the statements
a thirty-member roster issues are the same number, and each member is still
shown their own roles — the organization's grants with the site-wide ones
removed. Restoring the per-member loop turns that constant into a count that
climbs with the organization and fails the cost checks; a batching that lost
the subtraction would show a site-wide role as one the organization conferred
and fail the content checks.

Run: uv run hyper-test org_saas_members_page_cost
"""

import asyncio
from dataclasses import dataclass, field

import services.org_saas.app as service
from hyperdjango.auth.user import Group, User, UserGroup, ensure_rbac_tables
from hyperdjango.database import Database
from hyperdjango.testkit import check, finish, run_main

SMALL_MEMBERS = 1
LARGE_MEMBERS = 30

# Every statement-issuing method on the pool. A page that reached PostgreSQL
# through one this list missed would be counted as free.
QUERY_METHODS: tuple[str, ...] = (
    "query",
    "query_one",
    "query_val",
    "query_tuples",
    "query_json",
    "execute",
)


@dataclass(slots=True)
class StatementCounter:
    """A tally of every statement issued at the ``Database`` boundary.

    Counted on the class rather than on one instance, so a statement the page
    issues through any pool — the application's, the organization service's —
    lands in the same total. That total is what the call actually asked
    PostgreSQL for, not an inference from reading the code.
    """

    n: int = 0
    recording: bool = False
    originals: dict[str, object] = field(default_factory=dict)

    def install(self) -> None:
        for name in QUERY_METHODS:
            original = Database.__dict__[name]
            self.originals[name] = original
            # dynamic-attr: the names being wrapped are QUERY_METHODS, chosen
            # at runtime so one wrapper covers every pool entry point.
            setattr(Database, name, self._wrap(original))

    def restore(self) -> None:
        for name, original in self.originals.items():
            # dynamic-attr: undoes the install above, by the same names.
            setattr(Database, name, original)

    def _wrap(self, original):
        counter = self

        async def counted(pool, *args, **kwargs):
            if counter.recording:
                counter.n += 1
            return await original(pool, *args, **kwargs)

        return counted

    async def measure(self, call):
        await call()  # warm caches and prepared statements: steady state
        self.n = 0
        self.recording = True
        try:
            result = await call()
        finally:
            self.recording = False
        return self.n, result


async def _make_user(username: str) -> User:
    return await User.objects.create(
        username=username,
        email=f"{username}@example.test",
        password_hash="x",
    )


async def _grant_site_wide(user_id: int, group_name: str) -> None:
    """Give a user a role that is NOT the organization's to confer."""
    group = await Group.objects.filter(name=group_name).first()
    if group is None:
        group = await Group.objects.create(name=group_name, description="site-wide")
    await UserGroup.objects.create(user_id=user_id, group_id=group.id, tenant_id=None)


async def run_tests() -> None:
    # The RBAC tables are `hyper setup`'s to create from the models; the
    # application's own startup assumes they exist and seeds the organization
    # role templates into them.
    await service.app.db.connect()
    await ensure_rbac_tables(service.app.db)
    await service.app.startup()
    counter = StatementCounter()
    counter.install()
    try:
        owner = await _make_user("cost-owner")
        small = await service.orgs.create_org(owner, "cost-small", "Cost Small")
        # The unseated plan, so the roster the cost is measured on is as large
        # as the check needs rather than as large as the default plan allows.
        large = await service.orgs.create_org(
            owner, "cost-large", "Cost Large", plan="business"
        )

        # Adding an existing account asks for its consent unless an operator
        # does it; the fixture is the operator provisioning the roster.
        operator = await User.objects.create(
            username="cost-operator",
            email="cost-operator@example.test",
            password_hash="x",
            is_superuser=True,
        )
        members: list[User] = []
        for index in range(LARGE_MEMBERS - 1):
            member = await _make_user(f"cost-m{index:03d}")
            members.append(member)
            await service.orgs.add_member(operator, large, member.id, roles=("member",))

        # One member of the large organization also holds a site-wide role.
        # The page must not show it as something the organization conferred.
        await _grant_site_wide(members[0].id, "cost-site-auditor")

        print("\n── the roster costs the same whatever the organization's size ──")
        small_count, small_rows = await counter.measure(
            lambda: service._members_of(small.id)
        )
        large_count, large_rows = await counter.measure(
            lambda: service._members_of(large.id)
        )

        check(
            f"the small roster holds its {SMALL_MEMBERS} member",
            len(small_rows) == SMALL_MEMBERS and small_rows[0]["user_id"] == owner.id,
            str(small_rows),
        )
        check(
            f"the large roster holds all {LARGE_MEMBERS}",
            len(large_rows) == LARGE_MEMBERS,
            str(len(large_rows)),
        )
        check(
            f"the same statement count serves {SMALL_MEMBERS} member and "
            f"{LARGE_MEMBERS} ({small_count} vs {large_count})",
            small_count == large_count,
            f"{large_count - small_count} extra statements for "
            f"{LARGE_MEMBERS - SMALL_MEMBERS} extra members",
        )
        check(
            "and that count is a handful, not a fan-out",
            large_count <= 8,
            f"{large_count} statements for a {LARGE_MEMBERS}-member roster",
        )

        print("\n── and it still says what each member may do ──")
        by_id = {row["user_id"]: row for row in large_rows}
        check(
            "the owner is shown the owner role",
            by_id[owner.id]["roles"] == ["owner"],
            str(by_id[owner.id]),
        )
        check(
            "an added member is shown the member role",
            by_id[members[1].id]["roles"] == ["member"],
            str(by_id[members[1].id]),
        )
        check(
            "a site-wide role is not shown as one the organization conferred",
            by_id[members[0].id]["roles"] == ["member"],
            str(by_id[members[0].id]),
        )
        check(
            "every member carries their own username and state",
            all(
                row["username"] != str(row["user_id"]) and row["state"] == "active"
                for row in large_rows
            ),
            str(large_rows[:3]),
        )
    finally:
        counter.restore()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
