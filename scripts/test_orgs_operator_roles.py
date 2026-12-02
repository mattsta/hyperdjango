# hyper-test: db_isolated
"""The admin can answer "who is an owner of this organization", and change it.

Roles are the whole subject of this layer — they live in ``hyper_user_groups``
scoped to the organization, and the service authorizes ownership by the
``owner`` ROLE — and the organization admin surfaced them in no form at all.
The `Membership` changelist showed `user_id`, `org_id`, `status`, `is_default`
and `joined_at`; `Organization` showed `owner_user_id`, which is the
DENORMALIZED column and not what `_require_owner` checks. The two can disagree,
and the admin showed only the one that is not authoritative. So the 3am
question after a compromised account — what could this user do, and in which
organizations — got "they are a member of org 7" and stopped, and changing a
role to de-escalate them was not possible from the admin at all.

`Organization.settings` had the opposite problem: a JSON column the guide
advertises, rendered by the generic change form as a text input, so saving an
organization's NAME wrote the browser's string over every key the application
had put there.

What this proves, against a real database and a real admin:

- the membership changelist renders a `roles` column that names the roles a
  member actually holds, once an organization is chosen, and says so rather
  than showing nothing when one is not;
- the role actions grant and revoke through `OrgService.set_roles`, so the
  grant lands in the RBAC table, the OTHER roles the member held survive, and
  the last owner is refused;
- the roles page lists the organization's owners from the role grants, and says
  so when `owner_user_id` names somebody who holds no owner role;
- the invitation changelist shows each invitation's state and withdraws one
  through the service, leaving the row and its history behind;
- the generic organization change form is refused, leaving `settings` exactly as
  it was.

Reverting any of them fails its own checks.

Run: uv run hyper-test orgs_operator_roles
"""

import asyncio

from hyperdjango import HyperApp
from hyperdjango.admin import ADMIN_SESSION_COOKIE, HyperAdmin
from hyperdjango.auth.passwords import hash_password
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, get_db, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.native._crypto import sign_data
from hyperdjango.orgs.admin import (
    INVITE_SLUG,
    MEMBERSHIP_SLUG,
    ORG_SLUG,
    ROLES_ACTION,
    register_org_admin,
)
from hyperdjango.orgs.models import (
    Membership,
    Organization,
    OrgInvite,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.service import OrgService, ensure_org_roles
from hyperdjango.orgs.session import (
    install_session_enrichment,
    uninstall_session_enrichment,
)
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

ADMIN_SECRET = "orgs-operator-test-secret-0123456789"
ADMIN_PASSWORD = "orgs-operator-test-password"

POLICY = OrgPolicy(
    direct_add=True,
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
    allow_switch=True,
)

FORM_HEADERS = {"content-type": "application/x-www-form-urlencoded"}


def build_app(service: OrgService) -> tuple[HyperApp, HyperAdmin]:
    """An application carrying a HyperAdmin with the organization tables on it."""
    app = HyperApp(title="orgs-operator-fixture", debug=False)
    app.use(SessionAuth(secret="orgs-operator-session-secret-0123456789"))
    admin = HyperAdmin(app, prefix="/admin", secret_key=ADMIN_SECRET)
    register_org_admin(admin, service=service)
    return app, admin


def admin_login(client: TestClient, username: str) -> str:
    """Sign a client into the admin and return its CSRF token."""
    client.post(
        "/admin/login/",
        data=f"username={username}&password={ADMIN_PASSWORD}",
        headers=FORM_HEADERS,
    )
    cookie = client._cookies.get(ADMIN_SESSION_COOKIE, "")
    return sign_data(f"csrf:{cookie}", ADMIN_SECRET)


def run_action(
    client: TestClient, csrf: str, slug: str, action: str, ids: list[int]
) -> int:
    """POST a bulk action, returning its status."""
    selected = "".join(f"&_selected={i}" for i in ids)
    resp = client.post(
        f"/admin/{slug}/",
        data=f"_action={action}{selected}&_csrf_token={csrf}",
        headers=FORM_HEADERS,
    )
    return resp.status


async def make_user(username: str, **fields) -> User:
    """Create a user, granting any privilege flag as the role that owns it.

    ``is_staff`` and ``is_superuser`` are site-wide ROLES and the columns are
    their projection, so the grant goes through
    ``PermissionChecker.set_global_role``. Writing the column alone leaves a
    user the admin's own login gate admits and every guard refuses.
    """
    roles = [
        role
        for column, role in (("is_staff", "staff"), ("is_superuser", "superuser"))
        if fields.pop(column, False)
    ]
    user = await User.objects.create(
        username=username,
        email=f"{username}@example.test",
        password_hash=hash_password(ADMIN_PASSWORD),
        **fields,
    )
    checker = PermissionChecker(get_db())
    for role in roles:
        await checker.set_global_role(user.id, role, True)
    return user


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    engine = MeterEngine(db)
    install_session_enrichment(POLICY)

    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await engine.ensure_tables()
        # Every custom action here records itself in the admin's own trail;
        # ensure_rbac_tables above provisions that table with the RBAC ones.
        await ensure_org_roles(db)

        service = OrgService(db, POLICY, engine=engine)
        app, _admin = build_app(service)

        staff = await make_user("operator-staff", is_staff=True, is_superuser=True)
        owner = await make_user("operator-owner")
        member = await make_user("operator-member")
        org = await service.create_org(owner, "operator-org", "Operator Org")
        await service.add_member(owner, org, member, roles=("member", "billing"))

        client = TestClient(app)
        csrf = admin_login(client, staff.username)
        # Asserted before anything else: an admin page answers 302 to a caller
        # who is not signed in, and every later check would read that redirect
        # as its own subject failing rather than as no session at all.
        check(
            "the administrator is signed in",
            client.get("/admin/").status == 200,
            str(client.get("/admin/").status),
        )

        print("\n── the roles column ──")
        resp = client.get(f"/admin/{MEMBERSHIP_SLUG}/")
        body = resp.text()
        check(
            "the changelist offers a roles column",
            resp.status == 200 and "Roles" in body,
            f"{resp.status}",
        )
        check(
            "unfiltered it says the roles are not loaded, rather than nothing",
            "filter by organization" in body,
            body[:200],
        )

        resp = client.get(f"/admin/{MEMBERSHIP_SLUG}/?filter_org_id={org.id}")
        body = resp.text()
        check(
            "filtered to one organization it names the roles each member holds",
            "owner" in body and "billing" in body,
            body[:200],
        )
        check(
            "and no longer says they are unknown",
            "filter by organization" not in body,
            body[:200],
        )

        print("\n── changing a role from the admin ──")
        membership = (
            await Membership.objects.using(db)
            .filter(user_id=member.id, org_id=org.id)
            .first()
        )
        status = run_action(
            client, csrf, MEMBERSHIP_SLUG, "grant_admin", [membership.id]
        )
        check("the grant action is accepted", status in (200, 302), str(status))
        roles = await service._role_names(db, member.id, org.id)
        check(
            "the admin role lands, and the roles already held survive",
            set(roles) == {"member", "billing", "admin"},
            str(roles),
        )

        run_action(client, csrf, MEMBERSHIP_SLUG, "revoke_admin", [membership.id])
        roles = await service._role_names(db, member.id, org.id)
        check(
            "revoking takes back only the role named",
            set(roles) == {"member", "billing"},
            str(roles),
        )

        owner_membership = (
            await Membership.objects.using(db)
            .filter(user_id=owner.id, org_id=org.id)
            .first()
        )
        run_action(client, csrf, MEMBERSHIP_SLUG, "revoke_owner", [owner_membership.id])
        roles = await service._role_names(db, owner.id, org.id)
        check(
            "the last owner keeps the owner role — the service refuses",
            "owner" in roles,
            str(roles),
        )

        run_action(client, csrf, MEMBERSHIP_SLUG, "grant_owner", [membership.id])
        roles = await service._role_names(db, member.id, org.id)
        check(
            "a second owner can be made from the admin",
            "owner" in roles,
            str(roles),
        )

        print("\n── who owns this organization ──")
        resp = client.get(f"/admin/{ORG_SLUG}/{ROLES_ACTION}/?org={org.slug}")
        body = resp.text()
        check(
            "the roles page lists the owners by role grant",
            resp.status == 200 and owner.username in body and member.username in body,
            f"{resp.status} {body[:200]}",
        )

        # The denormalized column and the grants can disagree; the page must
        # say so, because the service authorizes off the grants.
        stranger = await make_user("operator-stranger")
        record = await Organization.objects.using(db).filter(id=org.id).first()
        # authority-write: the disagreement this page exists to report cannot
        # be produced through the service, which keeps the column and the role
        # in step — writing the column directly is the only way to reach it.
        record.owner_user_id = stranger.id
        # authority-write: the same direct column write, saved
        await record.save(db=db)
        resp = client.get(f"/admin/{ORG_SLUG}/{ROLES_ACTION}/?org={org.slug}")
        check(
            "and reports a column that disagrees with the role grants",
            "holds no owner role here" in resp.text(),
            resp.text()[:300],
        )

        print("\n── invitations an operator can withdraw ──")
        invite, _token = await service.invite(owner, org, "wrong@example.test")
        resp = client.get(f"/admin/{INVITE_SLUG}/")
        check(
            "the invitation changelist shows its state",
            resp.status == 200 and "pending" in resp.text(),
            f"{resp.status} {resp.text()[:200]}",
        )
        status = run_action(client, csrf, INVITE_SLUG, "revoke_invites", [invite.id])
        check("the withdraw action is accepted", status in (200, 302), str(status))
        row = await OrgInvite.objects.using(db).filter(id=invite.id).first()
        check(
            "the row survives, marked withdrawn and naming who did it",
            row is not None
            and row.revoked_at is not None
            and row.revoked_by_user_id == staff.id,
            str(row),
        )

        print("\n── settings survive a generic edit ──")
        await service.update_settings(owner, org, {"locale": "fr", "retention": 30})
        resp = client.post(
            f"/admin/{ORG_SLUG}/{org.id}/",
            data=(
                f"slug={org.slug}&name=Renamed+Org&owner_user_id={owner.id}"
                f"&settings=&_csrf_token={csrf}"
            ),
            headers=FORM_HEADERS,
        )
        check(
            "the generic change form is refused — the table is read-only",
            resp.status == 405,
            f"{resp.status} {resp.text()[:200]}",
        )
        record = await Organization.objects.using(db).filter(id=org.id).first()
        check("the name is untouched", record.name != "Renamed Org", record.name)
        check(
            "and the settings are untouched",
            record.settings == {"locale": "fr", "retention": 30},
            str(record.settings),
        )
    finally:
        uninstall_session_enrichment()
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
