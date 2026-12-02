# hyper-test: db_isolated
"""The admin writes the organization tables only through ``OrgService``.

What was wrong: ``register_org_admin`` registered the organization tables with
the admin's generic add, change and delete forms switched on. Those forms write
a table the way they write any table, so for these tables they were a second
writer beside the service: "Add organization" stored the slug exactly as typed
(``'Acme Corp'``) and created an organization with no owner, no membership, no
subscription and no meter account; editing a subscription changed its plan and
seats without projecting the plan's quotas, firing ``subscription_changed``,
dropping the cached plan (stale for its whole TTL) or writing an audit row. The
static write-authority gate reads source, so it could not see a write the
generic admin performs at runtime.

What this proves, against a real database and a signed-in SUPERUSER (the one
user every permission check lets through):

- the set of models ``register_org_admin`` registers is enumerated from the
  admin itself, is not empty, and covers the organization, membership,
  invitation, subscription and API-key models;
- for EVERY one of them, every generic write path — the add form (GET and
  POST), the change form, the per-row delete, the list-editable save and the
  bulk "delete selected" — answers 405 with the unified error body, and after
  all of them every row of every organization table is exactly what it was;
- the changelists offer no "Add" button and no delete action;
- the service-backed "create organization" page produces a COMPLETE
  organization: the slug normalized, the administrator an active owner member
  holding the owner role, a subscription on the chosen plan, the organization's
  meter account, the service's RBAC audit line and the admin's own audit row;
  a taken slug is refused with nothing written;
- the subscription actions change a plan and a state through the service: the
  plan's metered cap is projected onto the organization's meter account,
  ``subscription_changed`` fires, the cached plan is dropped at once rather
  than after its TTL, and each change leaves an admin audit row.

Run: uv run hyper-test orgs_admin_write_authority
"""

import asyncio
from datetime import datetime
from urllib.parse import urlencode

from hyperdjango import HyperApp
from hyperdjango.admin import ADMIN_SESSION_COOKIE, BUILTIN_DELETE_ACTION, HyperAdmin
from hyperdjango.admin import _object_history as object_history
from hyperdjango.audit import ActivityEvent
from hyperdjango.auth.passwords import hash_password
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import (
    User,
    UserGroup,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, get_db, set_db
from hyperdjango.metering import (
    DimensionSpec,
    MeterAccount,
    MeterEngine,
    MeterQuota,
    org_account,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.native._crypto import sign_data
from hyperdjango.orgs.admin import (
    CREATE_ACTION,
    ORG_SLUG,
    SET_PLAN_ACTION_PREFIX,
    SET_STATE_ACTION_PREFIX,
    SUBSCRIPTION_SLUG,
    register_org_admin,
)
from hyperdjango.orgs.api_keys import OrgAPIKeyMixin
from hyperdjango.orgs.models import (
    Membership,
    MembershipState,
    Organization,
    OrgInvite,
    SubscriptionPeriod,
    SubscriptionState,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.plans import (
    Limit,
    Plan,
    PlanRegistry,
    current_plan,
    invalidate_plan_cache,
    subscription_changed,
)
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.roles import display_role
from hyperdjango.orgs.service import OWNER_ROLE, OrgService, ensure_org_roles
from hyperdjango.signing import SigningKey
from hyperdjango.testing import TestClient, TestResponse
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

KEY_TABLE = "orgs_admin_authority_keys"
ADMIN_SECRET = "orgs-admin-authority-secret-0123456789"
PASSWORD = "orgs-admin-authority-password"
FORM = {"content-type": "application/x-www-form-urlencoded"}
METER = "authority_meter"
SIGNAL_UID = "test_orgs_admin_write_authority"

POLICY = OrgPolicy(
    direct_add=True,
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
)

_METERING_TABLES = (
    "hyper_meter_event_values",
    "hyper_meter_events",
    "hyper_meter_aggregates",
    "hyper_meter_quotas",
    "hyper_meter_accounts",
    "hyper_meter_dimensions",
    "hyper_meters",
)

# One changed column per table: the edit each generic change form would have
# saved. The value is what a successful write would leave behind.
_HIJACK: dict[type, dict[str, str]] = {
    Organization: {"slug": "Hijacked Corp", "name": "Hijacked"},
    Membership: {"state": "suspended"},
    OrgInvite: {"email": "hijacked@example.test"},
    SubscriptionPeriod: {"plan": "big", "seats": "999"},
}
_KEY_HIJACK = {"name": "hijacked"}

# One column of one row as the driver returns it (JSONB arrives as a dict).
type Cell = (
    str | int | float | bool | datetime | dict[str, str | int | bool | None] | None
)


class AuthorityKey(OrgAPIKeyMixin, TimestampMixin):
    """The application's concrete organization key model for this suite."""

    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [SigningKey(secret="orgs-admin-authority-key-0123456789", version=1)]
        key_display_prefix = "sk_auth_"

    id: int = Field(primary_key=True, auto=True)


def make_registry() -> PlanRegistry:
    """free (default), team, and a metered big plan whose cap is observable."""
    registry = PlanRegistry()
    registry.register(Plan(name="free", seats=3, entitlements=frozenset()))
    registry.register(Plan(name="team", seats=10, entitlements=frozenset()))
    registry.register(
        Plan(
            name="big",
            seats=500,
            entitlements=frozenset({"sso"}),
            limits=(Limit("api_calls", 100, meter=METER, dimension="calls"),),
        )
    )
    return registry


async def make_user(name: str, *, superuser: bool = False) -> User:
    user = await User.objects.create(
        username=name,
        email=f"{name}@example.test",
        password_hash=hash_password(PASSWORD),
    )
    if superuser:
        await PermissionChecker(get_db()).set_global_role(user.id, "superuser", True)
    return user


def admin_login(client: TestClient, username: str) -> str:
    """Sign in and return the CSRF token the admin's forms carry."""
    client.post(
        "/admin/login/",
        data=f"username={username}&password={PASSWORD}",
        headers=FORM,
    )
    cookie = client._cookies.get(ADMIN_SESSION_COOKIE, "")
    return sign_data(f"csrf:{cookie}", ADMIN_SECRET)


def post(client: TestClient, path: str, fields: dict[str, str]) -> TestResponse:
    return client.post(path, data=urlencode(fields), headers=FORM)


def _form_value(value: str | int | float | bool | datetime | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "on" if value else ""
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _change_body(row: dict[str, Cell], hijack: dict[str, str]) -> dict[str, str]:
    """The row as the change form would post it, with the hijacked columns."""
    body = {
        column: _form_value(value)
        for column, value in row.items()
        if column not in ("id", "created_at", "updated_at")
        and isinstance(value, str | int | float | bool | datetime | None)
    }
    body.update(hijack)
    return body


async def snapshot(db: Database, tables: list[str]) -> dict[str, list[dict[str, Cell]]]:
    """Every row of every organization table, in id order."""
    return {
        table: [dict(r) for r in await db.query(f"SELECT * FROM {table} ORDER BY id")]
        for table in tables
    }


def refused_405(resp: TestResponse) -> tuple[bool, str]:
    """A 405 whose body is the unified error shape."""
    try:
        body = resp.json()
    except ValueError as exc:
        return False, f"{resp.status} not JSON: {exc}"
    ok = (
        resp.status == 405
        and isinstance(body, dict)
        and body.get("status") == 405
        and bool(body.get("detail"))
    )
    return ok, f"{resp.status} {body}"


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    engine = MeterEngine(db)
    changed_orgs: list[int] = []

    async def on_subscription_changed(sender, **_kwargs) -> None:
        changed_orgs.append(sender)

    subscription_changed.connect(on_subscription_changed, dispatch_uid=SIGNAL_UID)
    try:
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await engine.ensure_tables()
        for table in _METERING_TABLES:
            await db.execute(f"DELETE FROM {table}")
        await engine.define_meter(
            METER, [DimensionSpec("calls", "counter", "calls", "sum")]
        )
        await create_table_for_model(AuthorityKey, db=db)
        await ensure_org_roles(db)
        invalidate_plan_cache()

        registry = make_registry()
        service = OrgService(
            db, POLICY, registry=registry, engine=engine, api_key_model=AuthorityKey
        )
        app = HyperApp(title="orgs-admin-authority", debug=False)
        admin = HyperAdmin(app, prefix="/admin", secret_key=ADMIN_SECRET)
        before = set(admin._models)
        register_org_admin(admin, service=service, api_key_model=AuthorityKey)
        org_configs = [admin._models[s] for s in sorted(set(admin._models) - before)]

        print("\n── what register_org_admin registered ──")
        registered = {c.model_class for c in org_configs}
        check(
            "it registered the four organization tables and the key model",
            registered
            == {Organization, Membership, OrgInvite, SubscriptionPeriod, AuthorityKey},
            str(sorted(m.__name__ for m in registered)),
        )
        for config in org_configs:
            check(f"{config.slug} is read_only", config.read_only)
            check(
                f"{config.slug} offers no generic delete action",
                all(a.name != BUILTIN_DELETE_ACTION for a in config.actions),
                str([a.name for a in config.actions]),
            )

        # ── Fixture: one row in every table ──────────────────────────────
        root = await make_user("authority-root", superuser=True)
        member = await make_user("authority-member")
        acme = await service.create_org(root, "acme", "Acme", plan="team")
        await service.add_member(root, acme, member)
        await service.invite(root, acme, "invitee@example.test")
        await AuthorityKey.generate(
            org_id=acme.id, created_by_user_id=root.id, name="ci", scopes="read"
        )
        tables = [c.model_class._meta.table for c in org_configs]

        client = TestClient(app)
        csrf = admin_login(client, root.username)

        print("\n── every generic write path is refused ──")
        baseline = await snapshot(db, tables)
        for config in org_configs:
            table = config.model_class._meta.table
            rows = baseline[table]
            check(f"{config.slug} has a row to aim at", bool(rows), table)
            if not rows:
                continue
            row = rows[0]
            row_id = row["id"]
            hijack = _HIJACK.get(config.model_class, _KEY_HIJACK)
            base = f"/admin/{config.slug}"

            page = client.get(f"{base}/")
            check(
                f"{config.slug} changelist renders without an Add button",
                page.status == 200 and f"{base}/add/" not in page.text(),
                str(page.status),
            )
            ok, why = refused_405(client.get(f"{base}/add/"))
            check(f"GET {config.slug} add form is refused 405", ok, why)
            attempts = {
                "add": (f"{base}/add/", {**_change_body(row, hijack)}),
                "change": (f"{base}/{row_id}/", _change_body(row, hijack)),
                "save as new": (
                    f"{base}/{row_id}/",
                    {**_change_body(row, hijack), "_save_as": "1"},
                ),
                "delete": (f"{base}/{row_id}/delete/", {}),
                "list_editable save": (
                    f"{base}/save-list/",
                    {f"{col}_{row_id}": val for col, val in hijack.items()},
                ),
                "bulk delete": (
                    f"{base}/",
                    {"_action": BUILTIN_DELETE_ACTION, "_selected": str(row_id)},
                ),
            }
            for label, (path, fields) in attempts.items():
                resp = post(client, path, {**fields, "_csrf_token": csrf})
                ok, why = refused_405(resp)
                check(f"POST {config.slug} {label} is refused 405", ok, why)

        after = await snapshot(db, tables)
        for table in tables:
            check(
                f"{table} is unchanged after every refused write",
                after[table] == baseline[table],
                f"before={baseline[table]} after={after[table]}",
            )

        print("\n── creating an organization through the service ──")
        form = client.get(f"/admin/{ORG_SLUG}/{CREATE_ACTION}/")
        check(
            "the create page renders with a CSRF field",
            form.status == 200 and 'name="_csrf_token"' in form.text(),
            str(form.status),
        )
        resp = post(
            client,
            f"/admin/{ORG_SLUG}/{CREATE_ACTION}/",
            {"slug": "Acme Corp", "name": "Acme", "plan": "team", "_csrf_token": csrf},
        )
        location = resp.headers.get("location", "")
        check(
            "the create POST redirects to the changelist with a message",
            resp.status in (302, 303) and "msg=" in location,
            f"{resp.status} {location}",
        )
        org = await Organization.objects.filter(slug="acme-corp").first()
        check("the slug was normalized to acme-corp", org is not None)
        if org is not None:
            check(
                "no organization kept the slug as typed",
                await Organization.objects.filter(slug="Acme Corp").first() is None,
            )
            check("the administrator is the owner", org.owner_user_id == root.id)
            owner_row = await Membership.objects.filter(
                org_id=org.id, user_id=root.id
            ).first()
            check(
                "the administrator is an active member",
                owner_row is not None and owner_row.state is MembershipState.ACTIVE,
                str(owner_row),
            )
            grants = (
                await UserGroup.objects.select_related("group_id")
                .filter(tenant_id=org.id, user_id=root.id)
                .all()
            )
            check(
                "and holds the owner role inside it",
                OWNER_ROLE
                in {display_role(g.group_id.name) for g in grants if g.group_id},
                str([g.group_id.name for g in grants if g.group_id]),
            )
            sub = (
                await SubscriptionPeriod.objects.filter(org_id=org.id).current().first()
            )
            check(
                "it has a subscription on the chosen plan",
                sub is not None and sub.plan == "team" and sub.seats == 10,
                str(sub),
            )
            account = await MeterAccount.objects.filter(
                account_id=org_account(org.id)
            ).first()
            check("it has its meter account", account is not None)
            rbac = await ActivityEvent.objects.filter(
                verb="create_org", target_id=str(org.id)
            ).count()
            check("the service wrote its RBAC audit line", rbac == 1, str(rbac))
            history = await object_history(db, ORG_SLUG, org.id)
            check(
                "the admin wrote an 'add' audit row naming the administrator",
                len(history) == 1
                and history[0].verb == "add"
                and history[0].actor_id == root.id,
                str(history),
            )

        # Creating an organization announced a membership for the administrator,
        # which advances their auth epoch and ends the admin session — sign in
        # again, as the browser would.
        csrf = admin_login(client, root.username)
        count_before = await Organization.objects.count()
        resp = post(
            client,
            f"/admin/{ORG_SLUG}/{CREATE_ACTION}/",
            {"slug": "acme corp", "name": "Again", "_csrf_token": csrf},
        )
        location = resp.headers.get("location", "")
        check(
            "a taken slug is refused and reported",
            "err=" in location and "taken" in location,
            location,
        )
        check(
            "and writes no organization",
            await Organization.objects.count() == count_before,
        )

        print("\n── changing a plan and a state through the service ──")
        if org is not None:
            sub = (
                await SubscriptionPeriod.objects.filter(org_id=org.id).current().first()
            )
            warmed = (await current_plan(org.id, registry)).name
            check("the cached plan starts as team", warmed == "team", warmed)
            changed_orgs.clear()
            csrf = admin_login(client, root.username)
            resp = post(
                client,
                f"/admin/{SUBSCRIPTION_SLUG}/",
                {
                    "_action": f"{SET_PLAN_ACTION_PREFIX}big",
                    "_selected": str(sub.id),
                    "_csrf_token": csrf,
                },
            )
            location = resp.headers.get("location", "")
            check(
                "the plan action runs and reports",
                resp.status in (302, 303) and "msg=" in location,
                f"{resp.status} {location}",
            )
            row = (
                await SubscriptionPeriod.objects.filter(org_id=org.id).current().first()
            )
            check(
                "the subscription is on big with the plan's seats",
                row.plan == "big" and row.seats == 500,
                f"{row.plan}/{row.seats}",
            )
            now = (await current_plan(org.id, registry)).name
            check("the cached plan was dropped at once", now == "big", now)
            check(
                "subscription_changed fired for the organization",
                org.id in changed_orgs,
                str(changed_orgs),
            )
            quota = await MeterQuota.objects.filter(
                account_id=org_account(org.id)
            ).first()
            check(
                "the plan's metered cap was projected onto the meter account",
                quota is not None and quota.limit_value == 100.0,
                str(quota),
            )

            csrf = admin_login(client, root.username)
            post(
                client,
                f"/admin/{SUBSCRIPTION_SLUG}/",
                {
                    "_action": f"{SET_STATE_ACTION_PREFIX}past_due",
                    "_selected": str(sub.id),
                    "_csrf_token": csrf,
                },
            )
            row = (
                await SubscriptionPeriod.objects.filter(org_id=org.id).current().first()
            )
            check(
                "the state action moved the subscription to past_due",
                row.state is SubscriptionState.PAST_DUE,
                str(row.state),
            )
            now = (await current_plan(org.id, registry)).name
            check(
                "and the organization falls back to the default plan at once",
                now == "free",
                now,
            )
            history = await object_history(db, SUBSCRIPTION_SLUG, sub.id)
            check(
                "each subscription change left an admin 'change' audit row",
                len(history) == 2 and all(h.verb == "change" for h in history),
                str(history),
            )
    finally:
        subscription_changed.disconnect(dispatch_uid=SIGNAL_UID)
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
