#!/usr/bin/env python3
"""What one login costs the database, counted at the driver.

Materializing membership into the session is what makes the request path free:
the resolver and the organization guards are set lookups with no query behind
them. That bargain is paid for at login, once, and the price has to stay
honest.

It was not. The enricher read hyper_user_groups THREE times for one login. The
first read (get_user_roles_by_tenant) returns every role the user holds in
every scope, global roles included — the whole answer, in one statement. The
enricher then asked get_user_group_names(user_id, tenant=TenantKey.org(active)) for the
active organization's roles, which is a second read of the same table for a
subset of what it already had, and it did that on every login of every user.

The active membership's own entry now carries that set (an organization's
grants plus the user's global roles), so the active organization's roles are
read out of it instead of queried again.

That left four statements, and three of them were one question asked in three
round trips: the role read, then the direct-grant half and the group-grant half
of the organization-scoped permission computation. Those three are one
statement now (``PermissionChecker.roles_and_scoped_permissions``), so the
enricher costs the membership join plus one.

This counts every statement that reached the driver, through the platform's
own execute_wrapper, and asserts:

- a login with the enricher installed costs exactly two statements more than
  the same login without it: the membership join, and the combined role and
  permission read;
- hyper_user_groups is read exactly twice across the whole login — once
  globally by build_session_data, once by the enricher — not three times;
- the derived active-organization roles are EXACTLY what the query that was
  removed would have returned, and ``org_permissions`` is EXACTLY what the two
  separate halves produced, so neither saving costs accuracy.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.sessions import _SessionPermUser, build_session_data
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.orgs.context import org_context
from hyperdjango.orgs.models import (
    Membership,
    MembershipState,
    Organization,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.orgs.session import (
    _dual_forms,
    install_session_enrichment,
    uninstall_session_enrichment,
)
from hyperdjango.tenantref import TenantKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

#: Statements the organization enricher is allowed to add to a login: the
#: membership join, and the one statement that reads every role and the
#: organization-scoped effective permissions together.
ENRICHER_BUDGET = 2

#: How many times the whole login may read hyper_user_groups: once globally in
#: build_session_data, once in the enricher.
ROLE_TABLE_READS = 2


def _normalize(sql: str) -> str:
    return " ".join(sql.split())


#: How build_session_data's ORM read of the group rows begins. The ORM quotes
#: every identifier it emits, so the select list names the table quoted.
ORM_ROLE_SELECT_PREFIX = 'SELECT "hyper_user_groups".'

#: The enricher's hand-written role branch, which joins the same table under an
#: alias. Hand-written SQL is not quoted, and this spelling appears ONLY in the
#: statement that materializes the user's group rows — the CTE seeds inside the
#: permission statements read the table without joining it.
ENRICHER_ROLE_JOIN = "FROM hyper_user_groups ug"


async def _count(db: Database, user_id: int, username: str) -> list[str]:
    """Every statement one login sends, normalized to one line each."""
    seen: list[str] = []

    def record(execute, sql, params):
        seen.append(_normalize(sql))
        return execute(sql, params)

    with db.execute_wrapper(record):
        await build_session_data(user_id, db, id=user_id, username=username)
    return seen


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)

        checker = PermissionChecker(db)
        await checker.create_default_permissions("project", "Project")
        # authority-write: fixture organizations; this file tests the login's query cost, not how one is created
        home = await Organization.objects.create(slug="cost-home", name="Cost Home")
        # authority-write: a fixture organization; this file tests the login's query cost, not how one is created
        away = await Organization.objects.create(slug="cost-away", name="Cost Away")

        user = await User.objects.create(
            username="orgs_login_cost", email="cost@example.test", password_hash="x"
        )
        # authority-write: the enricher reads membership ROWS, and this fixture
        # needs two active memberships rather than the side effects of a
        # sequence of authorized service calls.
        await Membership.objects.create(
            user_id=user.id,
            org_id=home.id,
            is_default=True,
            state=MembershipState.ACTIVE,
        )
        # authority-write: the fixture needs exactly these membership ROWS, not
        # the side effects of a sequence of authorized service calls.
        await Membership.objects.create(
            user_id=user.id,
            org_id=away.id,
            is_default=False,
            state=MembershipState.ACTIVE,
        )
        await checker.create_group("admin", tenant=TenantKey.org(home.id))
        await checker.create_group("billing", tenant=TenantKey.org(away.id))
        await checker.create_group("beta")
        await checker.grant_role(user.id, "admin", tenant=TenantKey.org(home.id))
        await checker.grant_role(user.id, "billing", tenant=TenantKey.org(away.id))
        await checker.grant_role(user.id, "beta")
        await checker.grant_tenant_perm(
            user.id, "change_project", "project", TenantKey.org(home.id)
        )

        print("\n── What the enricher adds ──")
        control = await _count(db, user.id, user.username)
        install_session_enrichment(OrgPolicy())
        with_orgs = await _count(db, user.id, user.username)

        added = len(with_orgs) - len(control)
        check(
            f"the enricher adds exactly {ENRICHER_BUDGET} statements to a login",
            added == ENRICHER_BUDGET,
            f"control={len(control)} with_orgs={len(with_orgs)} added={added}",
        )

        # The role-membership reads proper — the statements that materialize a
        # user's group rows: build_session_data's ORM select, and the enricher's
        # combined read, which names the table in its role branch.
        role_reads = [
            sql
            for sql in with_orgs
            if sql.startswith(ORM_ROLE_SELECT_PREFIX) or ENRICHER_ROLE_JOIN in sql
        ]
        check(
            f"a login reads hyper_user_groups {ROLE_TABLE_READS} times, not three",
            len(role_reads) == ROLE_TABLE_READS,
            f"{len(role_reads)} read(s): {[sql[:60] for sql in role_reads]}",
        )
        check(
            "the membership join is read once",
            sum('FROM "hyper_memberships"' in sql for sql in with_orgs) == 1,
            str([sql[:60] for sql in with_orgs if "hyper_memberships" in sql]),
        )
        scoped = [sql for sql in with_orgs if "tenant_id = $3::bigint" in sql]
        check(
            "and the roles and the organization's permissions arrive together",
            len(scoped) == 1
            and "hyper_user_permissions" in scoped[0]
            and "hyper_group_permissions" in scoped[0]
            and "FROM hyper_user_groups ug" in scoped[0],
            f"{len(scoped)} scoped statement(s): {[sql[:80] for sql in scoped]}",
        )

        print("\n── The derived roles are the queried roles ──")
        session = await build_session_data(
            user.id, db, id=user.id, username=user.username
        )
        active = session["active_org_id"]
        queried = await PermissionChecker(db).get_user_group_names(
            user.id, tenant=TenantKey.org(active)
        )
        check(
            "the active organization is the default membership",
            active == home.id,
            str(active),
        )
        check(
            "org_roles matches the scoped query exactly",
            session["org_roles"] == queried,
            f"derived={session['org_roles']} queried={queried}",
        )
        check(
            "which is the organization's roles plus the global ones",
            set(queried) == {"admin", "beta"},
            str(queried),
        )

        print("\n── The combined permissions are the separate permissions ──")
        # What the two halves produced before they were one statement: the
        # authority for an effective permission set, asked inside the active
        # organization, dual-formed the way the session stores it.
        with org_context(active):
            halves = await PermissionChecker(db)._get_all_permissions(
                _SessionPermUser(user.id)
            )
        expected = _dual_forms(set(halves))
        check(
            "org_permissions matches the two-statement computation exactly",
            session["org_permissions"] == expected,
            f"combined={session['org_permissions']} halves={expected}",
        )
        check(
            "and it is the tenant grant, in both the forms a session stores",
            set(expected) == {"project.change_project", "change_project"},
            str(expected),
        )

        # A role read still answers for every scope, including the one the
        # active organization is not, so a claim on another membership gets its
        # own roles without a second query.
        scoped_auth = await PermissionChecker(db).roles_and_scoped_permissions(
            user.id, permissions_in=TenantKey.org(home.id)
        )
        check(
            "the combined read returns every scope's roles",
            scoped_auth.roles_by_scope
            == {
                None: ["beta"],
                TenantKey.org(home.id): ["admin"],
                TenantKey.org(away.id): ["billing"],
            },
            str(scoped_auth.roles_by_scope),
        )
        roles_only = await PermissionChecker(db).roles_and_scoped_permissions(user.id)
        check(
            "and computes no permissions when no tenant is named",
            roles_only.permissions == frozenset()
            and roles_only.roles_by_scope == scoped_auth.roles_by_scope,
            str(roles_only.permissions),
        )
    finally:
        uninstall_session_enrichment()
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
