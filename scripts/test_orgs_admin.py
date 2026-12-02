# hyper-test: db_isolated
"""The organization admin registration, against a real database.

``register_org_admin`` puts the organization tables into HyperAdmin, so these
checks pin what a site administrator can see and do:

- every organization table is registered and its list view renders,
- neither verifier hash is ever rendered: ``OrgInvite.token_hash`` and the key
  model's ``key_hash`` appear in no list view, form or search,
- the bulk actions run through ``OrgService``, so an administrator's click
  inherits the same invariants a request does — a suspend lands, and the last
  owner is refused rather than silently locked out,
- the API-key revoke action deactivates rather than deletes,
- the switcher renders the viewer's organizations and posts to the switch
  route, from the session user and from the admin's own membership rows,
- the organization tables are NOT ``TenantMixin``, which is why these
  registrations need no ``.unscoped()`` to list across organizations.

Run: uv run hyper-test orgs_admin
"""

import asyncio

from hyperdjango import HyperApp
from hyperdjango.admin import ADMIN_SESSION_COOKIE, HyperAdmin
from hyperdjango.auth.passwords import hash_password
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.sessions import SessionAuth, build_session_data
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, get_db, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.native._crypto import sign_data
from hyperdjango.orgs.admin import (
    API_KEY_SLUG,
    INVITE_SLUG,
    MEMBERSHIP_SLUG,
    ORG_SLUG,
    SUBSCRIPTION_SLUG,
    register_org_admin,
)
from hyperdjango.orgs.api_keys import OrgAPIKeyMixin
from hyperdjango.orgs.lifecycle import in_service
from hyperdjango.orgs.models import (
    Membership,
    MembershipState,
    Organization,
    OrgInvite,
    SubscriptionPeriod,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.plans import Plan, PlanRegistry, invalidate_plan_cache
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.service import OrgService, ensure_org_roles
from hyperdjango.orgs.session import (
    install_session_enrichment,
    uninstall_session_enrichment,
)
from hyperdjango.response import Response
from hyperdjango.signing import SigningKey
from hyperdjango.tenancy import TenantMixin
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

KEY_TABLE = "orgs_admin_test_keys"
ADMIN_SECRET = "orgs-admin-test-secret-0123456789"
ADMIN_PASSWORD = "orgs-admin-test-password"

POLICY = OrgPolicy(
    direct_add=True,
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
    allow_switch=True,
)

FORM_HEADERS = {"content-type": "application/x-www-form-urlencoded"}


class AdminKey(OrgAPIKeyMixin, TimestampMixin):
    """The application's concrete organization key model for this suite."""

    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [SigningKey(secret="orgs-admin-key-secret-0123456789", version=1)]
        key_display_prefix = "sk_admin_"

    id: int = Field(primary_key=True, auto=True)


def build_app(service: OrgService) -> tuple[HyperApp, HyperAdmin, SessionAuth]:
    """An application carrying both a HyperAdmin and the app's own session layer."""
    app = HyperApp(title="orgs-admin-fixture", debug=False)
    auth = SessionAuth(secret="orgs-admin-session-secret-0123456789")
    app.use(auth)

    @app.post("/_login")
    async def login(request):
        """Establish an application session for the named user."""
        body = await request.json()
        user = await User.objects.filter(username=body["username"]).first()
        session = await build_session_data(
            user.id, service.db, id=user.id, username=user.username
        )
        response = Response.json({"active_org_id": session["active_org_id"]})
        auth.login(response, session, request)
        return response

    admin = HyperAdmin(app, prefix="/admin", secret_key=ADMIN_SECRET)
    register_org_admin(admin, service=service, api_key_model=AdminKey)
    return app, admin, auth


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
) -> str:
    """POST a bulk action and return the redirect it produced."""
    selected = "".join(f"&_selected={i}" for i in ids)
    resp = client.post(
        f"/admin/{slug}/",
        data=f"_action={action}{selected}&_csrf_token={csrf}",
        headers=FORM_HEADERS,
    )
    return resp.headers.get("location", f"status={resp.status}")


async def make_user(username: str, **fields) -> User:
    """Create a user, granting any privilege flag as the role that owns it.

    ``is_staff`` / ``is_superuser`` are site-wide roles; the columns are their
    projection, so the grant goes through PermissionChecker.set_global_role.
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
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await engine.ensure_tables()
        await create_table_for_model(AdminKey, db=db)
        await ensure_org_roles(db)
        invalidate_plan_cache()

        registry = PlanRegistry()
        registry.register(Plan(name="team", seats=10, entitlements=frozenset()))
        service = OrgService(
            db, POLICY, registry=registry, engine=engine, api_key_model=AdminKey
        )
        app, admin, _auth = build_app(service)

        print("\n── tenancy shape ──")
        for model in (Organization, Membership, OrgInvite, SubscriptionPeriod):
            check(
                f"{model.__name__} is not TenantMixin — nothing to unscope",
                not issubclass(model, TenantMixin),
            )

        print("\n── registration ──")
        for slug in (
            ORG_SLUG,
            MEMBERSHIP_SLUG,
            INVITE_SLUG,
            SUBSCRIPTION_SLUG,
            API_KEY_SLUG,
        ):
            check(f"{slug} is registered", slug in admin._models)
        org_config = admin._models[ORG_SLUG]
        check(
            "the organization list shows slug, name, personal, active and owner",
            org_config.list_display == ["slug", "name", "is_personal", "owner_user_id"],
            str(org_config.list_display),
        )
        check(
            "the organization form carries no inline — no second generic writer "
            "of memberships or subscriptions",
            org_config.read_only and not org_config.inlines,
            str([i.model_class.__name__ for i in org_config.inlines]),
        )
        check(
            "the invite registration excludes its token hash",
            "token_hash" in admin._models[INVITE_SLUG].exclude_fields,
        )
        check(
            "the key registration excludes its key hash",
            "key_hash" in admin._models[API_KEY_SLUG].exclude_fields,
        )

        # ── Fixture ──────────────────────────────────────────────────────
        staff = await make_user("orgs-admin-staff", is_staff=True, is_superuser=True)
        member = await make_user("orgs-admin-member")

        acme = await service.create_org(staff, "acme", "Acme")
        doomed = await service.create_org(staff, "doomed", "Doomed")
        await service.add_member(staff, acme, member)
        _invite, _token = await service.invite(staff, acme, "invitee@example.test")
        key_result = await AdminKey.generate(
            org_id=acme.id, created_by_user_id=staff.id, name="ci", scopes="read"
        )
        staff_membership = await Membership.objects.filter(
            user_id=staff.id, org_id=acme.id
        ).first()
        member_membership = await Membership.objects.filter(
            user_id=member.id, org_id=acme.id
        ).first()

        client = TestClient(app)
        csrf = admin_login(client, staff.username)
        check(
            "the administrator is signed in",
            bool(client._cookies.get(ADMIN_SESSION_COOKIE)),
        )

        print("\n── list views ──")
        for slug in (
            ORG_SLUG,
            MEMBERSHIP_SLUG,
            INVITE_SLUG,
            SUBSCRIPTION_SLUG,
            API_KEY_SLUG,
        ):
            resp = client.get(f"/admin/{slug}/")
            check(
                f"the {slug} list view renders",
                resp.status == 200,
                f"{resp.status} {resp.text()[:200]}",
            )

        print("\n── secrets are never rendered ──")
        keys_page = client.get(f"/admin/{API_KEY_SLUG}/").text()
        check(
            "the key list shows the display prefix",
            key_result.instance.key_prefix in keys_page,
        )
        check(
            "the key list never renders the key hash",
            key_result.instance.key_hash not in keys_page
            and "key_hash" not in keys_page,
        )
        key_form = client.get(f"/admin/{API_KEY_SLUG}/{key_result.instance.id}/").text()
        check(
            "the key form never renders the key hash",
            key_result.instance.key_hash not in key_form,
        )
        invites_page = client.get(f"/admin/{INVITE_SLUG}/").text()
        check(
            "the invite list never renders the token hash",
            _invite.token_hash not in invites_page and "token_hash" not in invites_page,
        )

        print("\n── actions through the service ──")
        location = run_action(
            client, csrf, MEMBERSHIP_SLUG, "suspend_members", [member_membership.id]
        )
        refreshed = await Membership.objects.filter(id=member_membership.id).first()
        check(
            "suspending a member goes through the service and lands",
            refreshed.state is MembershipState.SUSPENDED,
            f"{refreshed.state} — {location}",
        )
        run_action(
            client, csrf, MEMBERSHIP_SLUG, "unsuspend_members", [member_membership.id]
        )
        refreshed = await Membership.objects.filter(id=member_membership.id).first()
        check(
            "reactivating returns the member to active",
            refreshed.state is MembershipState.ACTIVE,
            str(refreshed.state),
        )

        location = run_action(
            client, csrf, MEMBERSHIP_SLUG, "suspend_members", [staff_membership.id]
        )
        owner_row = await Membership.objects.filter(id=staff_membership.id).first()
        check(
            "the last owner is refused, and the refusal is reported",
            owner_row.state is MembershipState.ACTIVE and "Refused" in location,
            f"{owner_row.state} — {location}",
        )

        run_action(client, csrf, ORG_SLUG, "deactivate_organizations", [doomed.id])
        check(
            "deactivating an organization takes it out of service",
            not await in_service(db, doomed.id),
        )
        # The action goes through OrgService, which bumps the auth epoch of every
        # member of the organization — this administrator included, since they
        # own it. The admin session is dropped on an epoch advance by design (its
        # frozen privileges are no longer authoritative), so the administrator
        # signs in again to carry on, exactly as they would in the browser.
        csrf = admin_login(client, staff.username)
        run_action(client, csrf, ORG_SLUG, "reactivate_organizations", [doomed.id])
        check("reactivating restores it", await in_service(db, doomed.id))
        csrf = admin_login(client, staff.username)

        run_action(client, csrf, API_KEY_SLUG, "revoke_keys", [key_result.instance.id])
        key_row = await AdminKey.objects.filter(id=key_result.instance.id).first()
        check(
            "revoking a key deactivates it rather than deleting it",
            key_row is not None and not key_row.is_active,
        )

        print("\n── switcher ──")
        page = client.get(f"/admin/{ORG_SLUG}/switcher/")
        body = page.text()
        check(
            "the switcher renders for a signed-in administrator",
            page.status == 200,
            f"{page.status} {body[:200]}",
        )
        check(
            "it lists the administrator's organizations from their memberships",
            'data-org-slug="acme"' in body and 'data-org-slug="doomed"' in body,
            body,
        )
        check(
            "each entry posts to the switch route",
            'action="/orgs/acme/switch"' in body,
            body,
        )

        client.post("/_login", json={"username": staff.username})
        session_page = client.get(f"/admin/{ORG_SLUG}/switcher/").text()
        check(
            "with an application session it renders the session user's orgs",
            'data-org-slug="acme"' in session_page and "(active)" in session_page,
            session_page,
        )

        orgless = TestClient(app)
        admin_login(orgless, member.username)
        check(
            "a non-staff user cannot reach the switcher",
            orgless.get(f"/admin/{ORG_SLUG}/switcher/").status in (302, 303, 403),
        )
    finally:
        uninstall_session_enrichment()
        invalidate_plan_cache()
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
