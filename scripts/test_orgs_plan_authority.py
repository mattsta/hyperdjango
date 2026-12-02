"""The customer chooses a self-serve plan; seats, state and contract plans are the operator's.

What was wrong. ``PUT /orgs/{slug}/plan`` — mounted whenever plans exist — and
``OrgService.set_plan`` authorized on ``subscription.change``, which the
customer's own ``owner`` and ``billing`` roles hold. They accepted any declared
plan and a free seat override (``seats=0`` is unlimited), and ``plans.set_plan``
forced the state to ``ACTIVE``. ``set_subscription_state`` — the seam a billing
adapter calls to record a failed payment — used the same permission. So an
organization's owner put themselves on the most expensive plan with unlimited
seats, reversed their own ``PAST_DUE`` either directly or by changing plans,
and none of those writes left an audit row. ``create_org(plan=...)`` let any
creator name any plan too.

What the fix is. Two parties, two permissions. The customer, on
``subscription.change``, chooses only among plans declared ``self_serve``
(``Plan.self_serve``, default True) — through the service, through
``create_org(plan=...)`` and through the route, which now takes a plan name and
nothing else. Everything else — a plan that is not self-serve, any seat
override, any state — needs ``subscription.admin``, an operator permission no
organization role carries and which only counts when held site-wide. A plan
change keeps the subscription's state, and every plan and state write records
an audit row in its own transaction.

What this proves, over HTTP and through the service: the owner's PUT of a
contract plan is refused and the row is unchanged; a seat override in the body
is refused by name (400) and does not reach the row; the owner's seat override and state change through
the service are refused with the row unchanged; a plan change out of
``PAST_DUE`` stays ``PAST_DUE``; a superuser and an account holding
``subscription.admin`` site-wide may do what the owner may not, while the same
permission granted INSIDE the organization does nothing; creating an
organization on a contract plan needs the operator; the writes are audited; and
no organization role may be declared carrying the operator permission.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango import HyperApp
from hyperdjango.audit import ActivityEvent
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.sessions import SessionAuth, build_session_data
from hyperdjango.auth.user import (
    User,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs import install_organizations, uninstall_organizations
from hyperdjango.orgs.metering import ensure_org_meters
from hyperdjango.orgs.models import (
    Organization,
    SubscriptionPeriod,
    SubscriptionState,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.plans import Plan, PlanRegistry, invalidate_plan_cache
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.roles import (
    ORG_ROLE_PERMISSIONS,
    PERM_SUBSCRIPTION_ADMIN,
    register_org_role,
)
from hyperdjango.orgs.service import OrgAuthorizationError, ensure_org_roles
from hyperdjango.response import Response
from hyperdjango.tenantref import TenantKey
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

POLICY = OrgPolicy(
    direct_add=True,
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
)


async def make_user(name: str, **fields) -> User:
    return await User.objects.create(
        username=name, email=f"{name}@example.test", password_hash="x", **fields
    )


async def subscription(db, org_id: int) -> SubscriptionPeriod:
    invalidate_plan_cache(org_id)
    return (
        await SubscriptionPeriod.objects.using(db)
        .filter(org_id=org_id)
        .current()
        .first()
    )


async def refused(coro) -> bool:
    try:
        await coro
    except OrgAuthorizationError:
        return True
    return False


async def audit_actions(db, org_id: int) -> list[tuple[str, int | None]]:
    rows = (
        await ActivityEvent.objects.using(db)
        .filter(target_type="subscription", target_id=str(org_id))
        .order_by("id")
        .all()
    )
    return [(row.verb, row.actor_id) for row in rows]


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    app = None
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await ensure_org_roles(db)
        engine = MeterEngine(db)
        await engine.ensure_tables()
        await ensure_org_meters(engine)
        invalidate_plan_cache()

        plans = PlanRegistry()
        plans.register(
            Plan(name="free", seats=3, entitlements=frozenset()), default=True
        )
        plans.register(Plan(name="team", seats=10, entitlements=frozenset({"api"})))
        plans.register(
            Plan(
                name="enterprise",
                seats=500,
                entitlements=frozenset({"sso"}),
                self_serve=False,
            )
        )

        app = HyperApp(title="plan-authority", debug=False, database=DB_URL)
        auth = SessionAuth(secret="plan-authority-session-secret-0123456789")
        app.use(auth)
        service = install_organizations(
            app, policy=POLICY, plans=plans, routes_prefix="/api"
        )

        @app.post("/_login")
        async def login(request):
            body = await request.json()
            user = await User.objects.filter(username=body["username"]).first()
            session = await build_session_data(
                user.id, db, id=user.id, username=user.username
            )
            response = Response.json({"ok": True})
            auth.login(response, session, request)
            return response

        owner = await make_user("owner")
        operator = await make_user("operator", is_superuser=True)
        billing_bot = await make_user("billing_bot")
        insider = await make_user("insider")
        org = await service.create_org(owner, "cust", "Customer")
        await service.add_member(owner, org, insider, roles=("billing",))
        checker = PermissionChecker(db)
        # The billing adapter's account: subscription.admin held site-wide.
        await checker.grant_user_perm(billing_bot.id, "admin", "subscription")
        # The same permission granted INSIDE the organization counts for nothing.
        await checker.grant_tenant_perm(
            insider.id, "admin", "subscription", TenantKey.org(org.id)
        )

        print("\n── The owner over HTTP ──")
        client = TestClient(app)
        client.post("/_login", json={"username": "owner"})
        response = client.put("/api/orgs/cust/plan", json={"plan": "enterprise"})
        row = await subscription(db, org.id)
        check(
            "the owner's PUT of a contract plan is refused",
            response.status == 403,
            f"{response.status} {response.text()[:160]}",
        )
        check("…and the row is still on the free plan", row.plan == "free")
        before = await subscription(db, org.id)
        response = client.put("/api/orgs/cust/plan", json={"plan": "team", "seats": 0})
        row = await subscription(db, org.id)
        check(
            "a seat override in the body is refused by name, not dropped",
            response.status == 400 and "seats" in response.json().get("errors", {}),
            f"{response.status} {response.text()[:160]}",
        )
        check(
            "…and never reaches the row",
            row.plan == before.plan and row.seats == before.seats,
            f"{row.plan} {row.seats}",
        )
        response = client.put("/api/orgs/cust/plan", json={"plan": "team"})
        row = await subscription(db, org.id)
        check(
            "a self-serve plan is the customer's choice",
            response.status == 200 and row.plan == "team" and row.seats == 10,
            f"{response.status} {row.plan} {row.seats}",
        )

        print("\n── The owner through the service ──")
        check(
            "the owner's seat override is refused",
            await refused(service.set_plan(owner, org, "team", seats=0)),
        )
        check("…and seats are unchanged", (await subscription(db, org.id)).seats == 10)
        await service.set_subscription_state(
            operator, org, SubscriptionState.PAST_DUE, external_ref="sub_1"
        )
        check(
            "the owner clearing their own PAST_DUE is refused",
            await refused(
                service.set_subscription_state(owner, org, SubscriptionState.ACTIVE)
            ),
        )
        check(
            "…and the subscription is still past due",
            (await subscription(db, org.id)).state is SubscriptionState.PAST_DUE,
        )
        response = client.put("/api/orgs/cust/plan", json={"plan": "free"})
        row = await subscription(db, org.id)
        check(
            "a plan change out of PAST_DUE keeps it PAST_DUE",
            response.status == 200
            and row.plan == "free"
            and row.state is SubscriptionState.PAST_DUE,
            f"{response.status} {row.plan} {row.state}",
        )
        check(
            "subscription.admin granted inside the organization does nothing",
            await refused(
                service.set_subscription_state(insider, org, SubscriptionState.ACTIVE)
            )
            and await refused(service.set_plan(insider, org, "free", seats=50)),
        )

        print("\n── The operator and the billing adapter ──")
        await service.set_subscription_state(billing_bot, org, SubscriptionState.ACTIVE)
        check(
            "the billing adapter's site-wide grant moves the state",
            (await subscription(db, org.id)).state is SubscriptionState.ACTIVE,
        )
        await service.set_plan(operator, org, "enterprise", seats=0)
        row = await subscription(db, org.id)
        check(
            "the operator binds a contract plan with unlimited seats",
            row.plan == "enterprise" and row.seats == 0,
        )
        actions = await audit_actions(db, org.id)
        check(
            "every plan and state write left an audit row naming its actor",
            ("set_plan", owner.id) in actions
            and ("set_subscription_state", operator.id) in actions
            and ("set_subscription_state", billing_bot.id) in actions
            and ("set_plan", operator.id) in actions,
            str(actions),
        )

        print("\n── Creating an organization on a plan ──")
        check(
            "creating an organization on a contract plan is refused to a customer",
            await refused(service.create_org(owner, "freeloader", plan="enterprise")),
        )
        check(
            "…and no organization was written",
            await Organization.objects.using(db).filter(slug="freeloader").first()
            is None,
        )
        made = await service.create_org(owner, "teamco", plan="team")
        check(
            "a self-serve plan at creation is the creator's choice",
            (await subscription(db, made.id)).plan == "team",
        )
        contract = await service.create_org(operator, "bigco", plan="enterprise")
        check(
            "the operator creates an organization on a contract plan",
            (await subscription(db, contract.id)).plan == "enterprise",
        )

        print("\n── No organization role carries the operator permission ──")
        check(
            "the owner template does not carry subscription.admin",
            PERM_SUBSCRIPTION_ADMIN not in ORG_ROLE_PERMISSIONS["owner"],
        )
        try:
            register_org_role(
                "plan_authority_rogue", rank=40, permissions=(PERM_SUBSCRIPTION_ADMIN,)
            )
            declared = True
        except ValueError:
            declared = False
        check("declaring an org role carrying it is refused", declared is False)
    finally:
        if app is not None:
            uninstall_organizations(app)
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
