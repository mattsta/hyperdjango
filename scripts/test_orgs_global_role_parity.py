#!/usr/bin/env python3
"""A global role answers the same in every one of a caller's organizations.

Roles reach a request from two places in the session. The ACTIVE
organization's roles come from ``get_user_group_names(user_id, tenant=...)``,
which merges the user's GLOBAL roles in — inside an organization a site-wide
role still holds. Every other membership's roles came from
``get_user_roles_by_tenant``, which deliberately does not merge them.

So one user holding one global role got two different answers from
``Require.org_role`` for that role, depending only on which of their
memberships the session happened to have active: allowed in the active one,
denied in every other. A site-wide "support" role worked on the organization
the agent last switched to and nowhere else, and switching back broke the one
that had just worked. An API key's principal already merged them
(``OrgAPIKeyAuth._org_roles`` reads the same scoped call the active
organization does), so a key authenticated by the same person answered yes
where their browser session answered no.

A global grant is global. Membership entries now carry the user's global roles
alongside the organization's own, which makes all three producers of a role set
agree.

This drives the real materializer against a real database, then the real
resolver and the real guard requirement:

- a globally granted role passes ``org_role`` in the ACTIVE organization,
- and passes it on a SECOND membership named by a header claim,
- while an organization-scoped role still does not leak from one membership to
  another in either direction,
- and the session entries themselves carry the merged set.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.sessions import build_session_data
from hyperdjango.auth.user import (
    SessionUser,
    User,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.guard.requirements import Require
from hyperdjango.guard.types import GuardContext
from hyperdjango.orgs.context import org_context
from hyperdjango.orgs.guard import register_org_requirements
from hyperdjango.orgs.models import (
    Membership,
    MembershipState,
    Organization,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.orgs.resolver import make_org_resolver
from hyperdjango.orgs.session import (
    install_session_enrichment,
    uninstall_session_enrichment,
)
from hyperdjango.request import Request
from hyperdjango.tenantref import TenantKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

POLICY = OrgPolicy()
GLOBAL_ROLE = "support"


def claim_request(user: SessionUser, slug: str) -> Request:
    """An authenticated request naming ``slug`` in the selection header."""
    request = Request(method="GET", path="/tickets", headers={"x-org-id": slug})
    request.user = user
    request.api_principal = None
    return request


async def allows(requirement, request, org_id: int) -> bool:
    ctx = GuardContext()
    with org_context(org_id):
        return await requirement.evaluate_fn(request, ctx) is None


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    register_org_requirements()
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)

        checker = PermissionChecker(db)
        # authority-write: fixture organizations; this file tests global role parity, not how one is created
        home = await Organization.objects.create(slug="parity-home", name="Home")
        # authority-write: a fixture organization; this file tests global role parity, not how one is created
        away = await Organization.objects.create(slug="parity-away", name="Away")

        user = await User.objects.create(
            username="orgs_global_role_parity",
            email="parity@example.test",
            password_hash="x",
        )
        # authority-write: the materializer reads membership ROWS, and this
        # fixture needs exactly two active memberships rather than the side
        # effects of a sequence of authorized service calls.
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

        # One GLOBAL role, and one role scoped to each organization.
        await checker.create_group(GLOBAL_ROLE)
        await checker.create_group("admin", tenant=TenantKey.org(home.id))
        await checker.create_group("billing", tenant=TenantKey.org(away.id))
        await checker.grant_role(user.id, GLOBAL_ROLE)
        await checker.grant_role(user.id, "admin", tenant=TenantKey.org(home.id))
        await checker.grant_role(user.id, "billing", tenant=TenantKey.org(away.id))

        install_session_enrichment(POLICY)
        session = await build_session_data(
            user.id, db, id=user.id, username=user.username
        )
        session_user = SessionUser(session)

        print("\n── What the session carries ──")
        check(
            "the default membership is the active one",
            session["active_org_id"] == home.id,
            str(session["active_org_id"]),
        )
        entries = {entry.id: entry for entry in session_user.orgs}
        check(
            "both memberships are materialized",
            set(entries) == {home.id, away.id},
            str(sorted(entries)),
        )
        check(
            "the active membership's entry carries the global role",
            GLOBAL_ROLE in entries[home.id].roles,
            str(sorted(entries[home.id].roles)),
        )
        check(
            "and so does the OTHER membership's entry",
            GLOBAL_ROLE in entries[away.id].roles,
            str(sorted(entries[away.id].roles)),
        )
        check(
            "the active organization's own role is still there",
            "admin" in entries[home.id].roles,
            str(sorted(entries[home.id].roles)),
        )
        check(
            "and does not leak into the other membership",
            "admin" not in entries[away.id].roles,
            str(sorted(entries[away.id].roles)),
        )
        check(
            "nor the other way round",
            "billing" in entries[away.id].roles
            and "billing" not in entries[home.id].roles,
            f"home={sorted(entries[home.id].roles)} away={sorted(entries[away.id].roles)}",
        )

        print("\n── The same role, under a header claim ──")
        resolve = make_org_resolver(POLICY)
        supporter = Require.org_role(GLOBAL_ROLE)

        active_ref = resolve(claim_request(session_user, home.slug))
        check(
            "a claim naming the active organization resolves to it",
            active_ref is not None and active_ref.tenant_id == home.id,
            str(active_ref),
        )
        check(
            "the global role passes org_role in the ACTIVE organization",
            await allows(supporter, claim_request(session_user, home.slug), home.id),
        )

        away_ref = resolve(claim_request(session_user, away.slug))
        check(
            "a claim naming the second membership resolves to it",
            away_ref is not None and away_ref.tenant_id == away.id,
            str(away_ref),
        )
        check(
            "the SAME global role passes org_role there too",
            await allows(supporter, claim_request(session_user, away.slug), away.id),
        )

        print("\n── Organization-scoped roles are still scoped ──")
        admin = Require.org_role("admin")
        check(
            "the home-scoped role passes at home",
            await allows(admin, claim_request(session_user, home.slug), home.id),
        )
        check(
            "and is refused on the second membership",
            not await allows(admin, claim_request(session_user, away.slug), away.id),
        )
    finally:
        uninstall_session_enrichment()
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
