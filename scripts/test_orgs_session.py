"""Organization materialization into the session, against a real database.

Membership reaches the request path exactly once, at login. These checks pin
what lands in the session and that it cannot be forged or drift:

- the shape of ``orgs`` / ``active_org_id`` / ``org_roles`` / ``org_permissions``,
  including per-membership roles and the dual qualified+bare permission forms,
- active-organization selection: the default membership, the single membership,
  else the lowest organization id,
- memberships that grant nothing (invited, suspended, deactivated organization)
  never appear,
- ``SessionUser`` exposes the same state as a frozenset surface,
- the four keys are refused through the ``request.session`` bridge, so an
  application write cannot self-grant membership,
- ``switch_active_org`` rebuilds a consistent session and refuses a non-member
  organization or a policy with switching disabled,
- unregistering the enricher stops materialization.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.sessions import _SessionDict, build_session_data
from hyperdjango.auth.user import (
    User,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.orgs.models import (
    DEACTIVATED,
    LIFECYCLE,
    Membership,
    MembershipState,
    Organization,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, OrgPolicyError
from hyperdjango.orgs.session import (
    install_session_enrichment,
    switch_active_org,
    uninstall_session_enrichment,
)
from hyperdjango.tenantref import TenantKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

MULTI = OrgPolicy(membership=MembershipMode.MULTI)
SINGLE = OrgPolicy(membership=MembershipMode.SINGLE, personal_org=False)
NO_SWITCH = OrgPolicy(allow_switch=False)


async def make_user(username: str) -> User:
    return await User.objects.create(
        username=username, email=f"{username}@example.test", password_hash="x"
    )


async def join(
    user: User,
    org: Organization,
    *,
    default: bool = False,
    state: MembershipState = MembershipState.ACTIVE,
) -> Membership:
    # authority-write: session enrichment is read from membership ROWS, and the fixture
    # needs each state shape directly rather than a sequence of authorized service
    # calls that happens to produce it
    return await Membership.objects.create(
        user_id=user.id, org_id=org.id, is_default=default, state=state
    )


def entry_for(session: dict[str, object], org_id: int) -> dict[str, object] | None:
    for entry in session["orgs"]:
        if entry["id"] == org_id:
            return entry
    return None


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

        # authority-write: fixture organizations; this file tests session materialization, not how one is created
        acme = await Organization.objects.create(slug="acme", name="Acme")
        # authority-write: a fixture organization; this file tests session materialization, not how one is created
        globex = await Organization.objects.create(slug="globex", name="Globex")
        # authority-write: a fixture organization; this file tests session materialization, not how one is created
        closed = await Organization.objects.create(slug="closed", name="Closed")
        # The fixture needs an organization out of service
        # without an owner to switch it, so the lifecycle event is written as
        # the service would write it
        # authority-write: the lifecycle event is written directly so session materialization is tested against an out-of-service organization on its own
        await closed.set_status(LIFECYCLE, DEACTIVATED, reason="fixture", db=db)

        # Two memberships with different roles in each, plus a global role, so
        # both halves of the rule are observable: an organization's roles reach
        # only its own entry, and a global role reaches every entry.
        user = await make_user("orgs_session_multi")
        await join(user, acme, default=True)
        await join(user, globex)
        await join(user, closed)

        await checker.create_group("admin", tenant=TenantKey.org(acme.id))
        await checker.create_group("billing", tenant=TenantKey.org(globex.id))
        await checker.create_group("beta_tester")
        await checker.grant_role(user.id, "admin", tenant=TenantKey.org(acme.id))
        await checker.grant_role(user.id, "billing", tenant=TenantKey.org(globex.id))
        await checker.grant_role(user.id, "beta_tester")
        await checker.grant_tenant_perm(
            user.id, "change_project", "project", TenantKey.org(acme.id)
        )
        await checker.grant_tenant_perm(
            user.id, "delete_project", "project", TenantKey.org(globex.id)
        )

        install_session_enrichment(MULTI)

        print("\n── Session shape ──")
        session = await build_session_data(
            user.id, db, id=user.id, username=user.username
        )
        check(
            "session carries all four organization keys",
            {"orgs", "active_org_id", "org_roles", "org_permissions"} <= set(session),
            str(sorted(session)),
        )
        check(
            "one entry per membership that grants something",
            {e["id"] for e in session["orgs"]} == {acme.id, globex.id},
            str(session["orgs"]),
        )
        acme_entry = entry_for(session, acme.id)
        check(
            "entry shape is id/slug/name/default/roles",
            set(acme_entry) == {"id", "slug", "name", "default", "roles"},
            str(acme_entry),
        )
        check("entry carries the slug", acme_entry["slug"] == "acme")
        check("entry carries the name", acme_entry["name"] == "Acme")
        check("default membership is flagged", acme_entry["default"] is True)
        check(
            "per-entry roles are that organization's, plus the global ones",
            acme_entry["roles"] == ["admin", "beta_tester"],
            str(acme_entry["roles"]),
        )
        check(
            "the other membership carries its own roles, and the global ones",
            entry_for(session, globex.id)["roles"] == ["beta_tester", "billing"],
            str(entry_for(session, globex.id)["roles"]),
        )
        check(
            "one organization's role does not reach another's entry",
            "admin" not in entry_for(session, globex.id)["roles"]
            and "billing" not in acme_entry["roles"],
            str(session["orgs"]),
        )
        check(
            "a deactivated organization never appears",
            entry_for(session, closed.id) is None,
        )

        print("\n── Active organization ──")
        check(
            "the default membership is active",
            session["active_org_id"] == acme.id,
            str(session["active_org_id"]),
        )
        check(
            "active-organization roles include the global role",
            set(session["org_roles"]) == {"admin", "beta_tester"},
            str(session["org_roles"]),
        )
        check(
            "active-organization permissions carry the qualified form",
            "project.change_project" in session["org_permissions"],
            str(session["org_permissions"]),
        )
        check(
            "active-organization permissions carry the bare form",
            "change_project" in session["org_permissions"],
        )
        check(
            "another organization's grant does not leak into the active one",
            "project.delete_project" not in session["org_permissions"],
            str(session["org_permissions"]),
        )

        print("\n── SessionUser surface ──")
        from hyperdjango.auth.user import SessionUser

        session_user = SessionUser(session)
        check("org_id is the active organization", session_user.org_id == acme.id)
        check("orgs is a tuple of entries", len(session_user.orgs) == 2)
        check(
            "org_roles is a frozenset",
            isinstance(session_user.org_roles, frozenset)
            and "admin" in session_user.org_roles,
        )
        check("in_org_role matches", session_user.in_org_role("admin"))
        check(
            "in_org_role rejects a role held elsewhere",
            not session_user.in_org_role("billing"),
        )
        check(
            "has_org_perm matches the bare form",
            session_user.has_org_perm("change_project"),
        )
        check(
            "has_org_perm matches the qualified form",
            session_user.has_org_perm("project.change_project"),
        )
        check(
            "has_org_perm denies another organization's grant",
            not session_user.has_org_perm("delete_project"),
        )
        check(
            "model_dump exposes org_id",
            session_user.model_dump()["org_id"] == acme.id,
        )

        print("\n── Reserved keys ──")
        bridge = _SessionDict(session)
        for key, forged in (
            ("orgs", [{"id": 999, "slug": "evil", "name": "Evil", "roles": ["owner"]}]),
            ("active_org_id", 999),
            ("org_roles", ["owner"]),
            ("org_permissions", ["project.delete_project"]),
        ):
            before = bridge[key]
            bridge[key] = forged
            check(
                f"session bridge refuses a write to {key!r}",
                bridge[key] == before,
                str(bridge[key]),
            )

        print("\n── Active-organization selection ──")
        solo = await make_user("orgs_session_single")
        await join(solo, globex)
        install_session_enrichment(SINGLE)
        solo_session = await build_session_data(solo.id, db, id=solo.id)
        check(
            "the single membership is active with no default flag",
            solo_session["active_org_id"] == globex.id,
            str(solo_session["active_org_id"]),
        )

        install_session_enrichment(MULTI)
        undecided = await make_user("orgs_session_first")
        await join(undecided, globex)
        await join(undecided, acme)
        first_session = await build_session_data(undecided.id, db, id=undecided.id)
        check(
            "with no default, the lowest organization id is active",
            first_session["active_org_id"] == min(acme.id, globex.id),
            str(first_session["active_org_id"]),
        )

        stranger = await make_user("orgs_session_none")
        stranger_session = await build_session_data(stranger.id, db, id=stranger.id)
        check("a user with no membership has no orgs", stranger_session["orgs"] == [])
        check(
            "a user with no membership has no active organization",
            stranger_session["active_org_id"] is None,
        )
        check(
            "a user with no membership has no organization authorization",
            stranger_session["org_roles"] == []
            and stranger_session["org_permissions"] == [],
        )

        invited = await make_user("orgs_session_invited")
        await join(invited, globex, state=MembershipState.SUSPENDED)
        invited_session = await build_session_data(invited.id, db, id=invited.id)
        check(
            "a suspended membership grants nothing",
            invited_session["orgs"] == [] and invited_session["active_org_id"] is None,
            str(invited_session["orgs"]),
        )

        print("\n── Switching ──")
        switched = await switch_active_org(
            user.id, db, globex.id, id=user.id, username=user.username
        )
        check(
            "switch makes the requested organization active",
            switched["active_org_id"] == globex.id,
            str(switched["active_org_id"]),
        )
        check(
            "switched roles are the new organization's plus global",
            set(switched["org_roles"]) == {"billing", "beta_tester"},
            str(switched["org_roles"]),
        )
        check(
            "switched permissions follow the new organization",
            "project.delete_project" in switched["org_permissions"]
            and "project.change_project" not in switched["org_permissions"],
            str(switched["org_permissions"]),
        )
        check(
            "switch preserves the membership list",
            {e["id"] for e in switched["orgs"]} == {acme.id, globex.id},
        )
        check(
            "switch carries extra session fields through",
            switched["username"] == user.username,
        )
        check(
            "switch does not mutate the original session",
            session["active_org_id"] == acme.id,
        )

        refused = None
        try:
            await switch_active_org(user.id, db, closed.id, id=user.id)
        except OrgPolicyError as exc:
            refused = str(exc)
        check(
            "switching into a deactivated organization is refused",
            refused is not None,
            refused,
        )

        refused = None
        try:
            await switch_active_org(stranger.id, db, acme.id, id=stranger.id)
        except OrgPolicyError as exc:
            refused = str(exc)
        check("switching to a non-member organization is refused", refused is not None)

        install_session_enrichment(NO_SWITCH)
        refused = None
        try:
            await switch_active_org(user.id, db, globex.id, id=user.id)
        except OrgPolicyError as exc:
            refused = str(exc)
        check(
            "switching is refused when the policy disables it",
            refused is not None,
            refused,
        )
        install_session_enrichment(MULTI)

        print("\n── Uninstall ──")
        uninstall_session_enrichment()
        plain = await build_session_data(user.id, db, id=user.id)
        check(
            "an uninstalled enricher writes no organization keys",
            "orgs" not in plain and "active_org_id" not in plain,
            str(sorted(plain)),
        )
        uninstall_session_enrichment()
        check("uninstalling twice is a no-op", "orgs" not in plain)
    finally:
        uninstall_session_enrichment()
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
