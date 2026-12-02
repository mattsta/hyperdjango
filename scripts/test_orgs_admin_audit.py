# hyper-test: db_isolated
"""The admin's safe actions are recorded, and the destructive one is gone.

The three actions the organization admin adds — the kill switch, suspending a
member, revoking an API key — ran through the generic bulk-action handler,
which writes no admin audit row and bumps no metric. The auto-added "Delete
selected" did both, because it goes through the row writer. So the one
irreversible action was recorded and the three correct, recommended ones were
invisible: after an operator killed an organization at 03:00 the admin audit
log showed nothing had happened, ``hyperdjango_admin_actions_total`` showed
nothing had happened, and the only trace was a signal nothing consumes by
default.

The same registration put "Delete selected" at the TOP of the dropdown on
every organization table, above the kill switch — the reversible action an
operator actually wants when an organization has to stop working, ahead of the
one that takes the memberships, invitations, subscription and keys with it.
This admin first worked around that by declaring the built-in delete action
itself, last; ``HyperAdmin.register`` now appends it rather than inserting it,
so the ordering these registrations get is the platform's default and the
declaration is gone.

What this proves: each of the three actions writes an audit row naming the
administrator and the row it touched, each moves the admin action counter, and
the organization tables offer no generic delete action at all (they are
read-only; every write is a service action).

Run: uv run hyper-test orgs_admin_audit
"""

import asyncio

from hyperdjango import HyperApp
from hyperdjango.admin import ADMIN_SESSION_COOKIE, HyperAdmin
from hyperdjango.admin import _object_history as object_history
from hyperdjango.audit import ActivityEvent
from hyperdjango.auth.passwords import hash_password
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, get_db, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.native._crypto import sign_data
from hyperdjango.orgs.admin import (
    API_KEY_SLUG,
    MEMBERSHIP_SLUG,
    ORG_SLUG,
    register_org_admin,
)
from hyperdjango.orgs.api_keys import OrgAPIKeyMixin
from hyperdjango.orgs.models import (
    Membership,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.service import OrgService, ensure_org_roles
from hyperdjango.signing import SigningKey
from hyperdjango.telemetry import metrics as tel_metrics
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

KEY_TABLE = "orgs_admin_audit_keys"
ADMIN_SECRET = "orgs-admin-audit-secret-0123456789"
ADMIN_PASSWORD = "orgs-admin-audit-password"

POLICY = OrgPolicy(
    direct_add=True,
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
    allow_switch=True,
)

FORM_HEADERS = {"content-type": "application/x-www-form-urlencoded"}


class AuditKey(OrgAPIKeyMixin, TimestampMixin):
    """The application's concrete organization key model for this suite."""

    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [SigningKey(secret="orgs-admin-audit-key-0123456789", version=1)]
        key_display_prefix = "sk_audit_"

    id: int = Field(primary_key=True, auto=True)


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


def _admin_actions(slug: str) -> float:
    """The admin action counter for one model slug, across all actions."""
    total = 0.0
    for line in tel_metrics.collect_prometheus_text().decode().splitlines():
        if line.startswith("#") or not line.startswith(
            "hyperdjango_admin_actions_total"
        ):
            continue
        labels, _, value = line.partition(" ")
        if f'model="{slug}"' in labels:
            total += float(value)
    return total


async def _history(db: Database, slug: str, object_id: int) -> list[ActivityEvent]:
    return await object_history(db, slug, object_id)


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    engine = MeterEngine(db)
    tel_metrics.enable()

    try:
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await engine.ensure_tables()
        await create_table_for_model(AuditKey, db=db)
        await ensure_org_roles(db)

        service = OrgService(db, POLICY, engine=engine, api_key_model=AuditKey)
        app = HyperApp(title="orgs-admin-audit-fixture", debug=False)
        admin = HyperAdmin(app, prefix="/admin", secret_key=ADMIN_SECRET)
        register_org_admin(admin, service=service, api_key_model=AuditKey)

        print("\n── the destructive action is not offered ──")
        for slug in (ORG_SLUG, MEMBERSHIP_SLUG, API_KEY_SLUG):
            names = [a.name for a in admin._models[slug].actions]
            check(
                f"{slug} offers no delete_selected — the tables are read-only "
                f"and every write is a service action",
                names and "delete_selected" not in names,
                f"{slug} actions in order: {names}",
            )

        staff = await make_user("orgs-audit-staff", is_staff=True, is_superuser=True)
        member = await make_user("orgs-audit-member")
        acme = await service.create_org(staff, "acme", "Acme")
        doomed = await service.create_org(staff, "doomed", "Doomed")
        await service.add_member(staff, acme, member)
        member_row = await Membership.objects.filter(
            user_id=member.id, org_id=acme.id
        ).first()
        key = await AuditKey.generate(
            org_id=acme.id, created_by_user_id=staff.id, name="ci", scopes="read"
        )

        client = TestClient(app)
        csrf = admin_login(client, staff.username)

        print("\n── the kill switch ──")
        before = _admin_actions(ORG_SLUG)
        run_action(client, csrf, ORG_SLUG, "deactivate_organizations", [doomed.id])
        rows = await _history(db, ORG_SLUG, doomed.id)
        check(
            "deactivating an organization writes an admin audit row",
            len(rows) == 1,
            f"{len(rows)} rows: {rows}",
        )
        check(
            "and the row names the administrator who threw the switch",
            rows and rows[0].actor_id == staff.id,
            str(rows[:1]),
        )
        check(
            "and the action is counted",
            _admin_actions(ORG_SLUG) - before >= 1.0,
            f"{before} → {_admin_actions(ORG_SLUG)}",
        )
        # The switch bumped every member's auth epoch, this administrator's
        # included, which ends their admin session exactly as it would in a
        # browser. Sign in again to carry on.
        csrf = admin_login(client, staff.username)

        print("\n── suspending a member ──")
        before = _admin_actions(MEMBERSHIP_SLUG)
        run_action(client, csrf, MEMBERSHIP_SLUG, "suspend_members", [member_row.id])
        rows = await _history(db, MEMBERSHIP_SLUG, member_row.id)
        check(
            "suspending a member writes an admin audit row",
            len(rows) == 1,
            f"{len(rows)} rows: {rows}",
        )
        check(
            "and the action is counted",
            _admin_actions(MEMBERSHIP_SLUG) - before >= 1.0,
            f"{before} → {_admin_actions(MEMBERSHIP_SLUG)}",
        )

        print("\n── a refusal records nothing ──")
        owner_row = await Membership.objects.filter(
            user_id=staff.id, org_id=acme.id
        ).first()
        before = _admin_actions(MEMBERSHIP_SLUG)
        location = run_action(
            client, csrf, MEMBERSHIP_SLUG, "suspend_members", [owner_row.id]
        )
        check("the last owner is refused", "Refused" in location, location)
        check(
            "and the refusal writes no audit row",
            not await _history(db, MEMBERSHIP_SLUG, owner_row.id),
            str(await _history(db, MEMBERSHIP_SLUG, owner_row.id)),
        )
        check(
            "and moves no counter",
            _admin_actions(MEMBERSHIP_SLUG) == before,
            f"{before} → {_admin_actions(MEMBERSHIP_SLUG)}",
        )

        print("\n── revoking a key ──")
        before = _admin_actions(API_KEY_SLUG)
        run_action(client, csrf, API_KEY_SLUG, "revoke_keys", [key.instance.id])
        rows = await _history(db, API_KEY_SLUG, key.instance.id)
        check(
            "revoking a key writes an admin audit row",
            len(rows) == 1,
            f"{len(rows)} rows: {rows}",
        )
        check(
            "and the row names the administrator who cut the credential",
            rows and rows[0].actor_id == staff.id,
            str(rows[:1]),
        )
        check(
            "and the action is counted",
            _admin_actions(API_KEY_SLUG) - before >= 1.0,
            f"{before} → {_admin_actions(API_KEY_SLUG)}",
        )

        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
