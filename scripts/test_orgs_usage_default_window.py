# hyper-test: db_isolated
"""``GET /orgs/{slug}/usage`` with no ``start`` reports the billing period.

What was wrong: the route defaulted its window to the thirty days before
``end``. Usage is summed over rollup buckets whose start falls inside the
window, so the answer depended on the calendar rather than on the period asked
about. ``period=daily`` summed thirty days of buckets when the caller asked for
the day; ``period=monthly`` on the first days after a short month started the
window before the previous month's bucket and summed two months. Every other
billing surface — the quota a plan enforces, ``orgs.usage_report`` — reads the
period ``metering.period_window`` names, so the route disagreed with them about
the same organization's usage.

What the test proves, over HTTP against a real database:

- with no ``start``/``end`` the echoed window is exactly the current
  ``period_window`` for the asked period, and usage recorded in the previous
  bucket is not in the total (a daily report excludes yesterday; a monthly
  report excludes last month);
- an ``end`` alone reports the period that ``end`` closes, so an ``end`` on a
  period boundary reports the period before it rather than an empty one;
- an explicit ``start`` is still honoured and reaches back as far as asked.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from hyperdjango import HyperApp
from hyperdjango.auth.sessions import SessionAuth, build_session_data
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.metering import BucketSize, DimensionSpec, MeterEngine, period_window
from hyperdjango.orgs.guard import register_org_requirements
from hyperdjango.orgs.metering import member_account
from hyperdjango.orgs.models import drop_org_tables, ensure_org_tables
from hyperdjango.orgs.plans import invalidate_plan_cache
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.resolver import make_org_resolver
from hyperdjango.orgs.routes import orgs_router
from hyperdjango.orgs.service import OrgService, ensure_org_roles
from hyperdjango.orgs.session import (
    install_session_enrichment,
    uninstall_session_enrichment,
)
from hyperdjango.response import Response
from hyperdjango.tenancy import TenantMiddleware
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.validation.core.coercion import format_datetime, parse_datetime

DB_URL = isolated_database_url()
METER = "usage_window_requests"

POLICY = OrgPolicy(
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
    allow_switch=True,
)


def build_app(service: OrgService, engine: MeterEngine) -> HyperApp:
    app = HyperApp(title="orgs-usage-window", debug=False)
    auth = SessionAuth(secret="orgs-usage-window-session-secret-0123456789")
    app.use(auth)
    app.use(TenantMiddleware(resolve_tenant=make_org_resolver(POLICY)))

    @app.post("/_login")
    async def login(request):
        body = await request.json()
        user = await User.objects.filter(username=body["username"]).first()
        session = await build_session_data(
            user.id, service.db, id=user.id, username=user.username
        )
        response = Response.json({"user_id": user.id})
        auth.login(response, session, request)
        return response

    app.router.include("", orgs_router(service, engine=engine))
    return app


def _usage(client: TestClient, query: str):
    return client.get(f"/orgs/acme/usage?meter={METER}&dimension=requests&{query}")


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    engine = MeterEngine(db)
    install_session_enrichment(POLICY)
    register_org_requirements()
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await engine.ensure_tables()
        await ensure_org_roles(db)
        await engine.define_meter(
            METER, [DimensionSpec("requests", "counter", "req", "sum")]
        )
        invalidate_plan_cache()
        service = OrgService(db, POLICY, engine=engine)
        app = build_app(service, engine)

        owner = await User.objects.create(
            username="window-owner",
            email="window-owner@example.test",
            password_hash="x",
        )
        client = TestClient(app)
        client.post("/_login", json={"username": owner.username})
        created = client.post("/orgs/", json={"slug": "acme", "name": "Acme"})
        check("the organization is created", created.status == 201, created.text())
        org_id = created.json()["id"]
        client.post("/_login", json={"username": owner.username})
        account = member_account(owner.id, org_id)

        now = datetime.now(UTC)
        month = period_window(BucketSize.MONTHLY, now)
        day = period_window(BucketSize.DAILY, now)
        # One event in each bucket the reports below must tell apart: this
        # instant, the day before today, and last month.
        await engine.record(METER, account, {"requests": 1}, recorded_at=now)
        await engine.record(
            METER, account, {"requests": 10}, recorded_at=day.start - timedelta(hours=1)
        )
        await engine.record(
            METER,
            account,
            {"requests": 100},
            recorded_at=month.start - timedelta(days=1),
        )
        # The day before today is in this month unless today is the 1st.
        yesterday_in_month = day.start > month.start

        resp = _usage(client, "period=daily")
        body = resp.json()
        check(
            "a daily report with no window names today's bucket",
            resp.status == 200
            and parse_datetime(body["start"]) == day.start
            and parse_datetime(body["end"]) == day.end,
            f"{resp.status} {resp.text()}",
        )
        check(
            "and counts today's usage only, not yesterday's",
            body["total"]["sum"] == 1.0,
            str(body.get("total")),
        )

        resp = _usage(client, "period=monthly")
        body = resp.json()
        check(
            "a monthly report with no window names this month",
            resp.status == 200
            and parse_datetime(body["start"]) == month.start
            and parse_datetime(body["end"]) == month.end,
            f"{resp.status} {resp.text()}",
        )
        check(
            "and leaves last month's usage out",
            body["total"]["sum"] == (11.0 if yesterday_in_month else 1.0),
            str(body.get("total")),
        )

        boundary = quote(format_datetime(month.start))
        resp = _usage(client, f"period=monthly&end={boundary}")
        body = resp.json()
        last_month = period_window(BucketSize.MONTHLY, month.start - timedelta(days=1))
        check(
            "an end on a period boundary reports the period it closes",
            resp.status == 200
            and parse_datetime(body["start"]) == last_month.start
            and body["total"]["sum"] == (100.0 if yesterday_in_month else 110.0),
            f"{resp.status} {resp.text()}",
        )

        reach = quote(format_datetime(month.start - timedelta(days=40)))
        resp = _usage(client, f"period=monthly&start={reach}")
        body = resp.json()
        check(
            "an explicit start reaches back as far as it asks",
            resp.status == 200 and body["total"]["sum"] == 111.0,
            f"{resp.status} {resp.text()}",
        )
    finally:
        uninstall_session_enrichment()
        invalidate_plan_cache()
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
