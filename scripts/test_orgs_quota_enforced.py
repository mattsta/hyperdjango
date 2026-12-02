"""A plan's REJECT cap denies the request, through the installer that ships.

``set_plan`` projects a plan's metered limits onto the organization's meter
account as quota rows, including ``action="reject"``. The installer built a
metering middleware that never read them: quota enforcement defaulted to off
and the enforcement hook was registered nowhere in the framework, the services
or the installer.

So an operator declared a hard cap, watched the quota row appear in the
database, and believed it was live. It was not. Usage was recorded exactly, a
quota check would have said no — and every request was served, with no metric,
no log and no signal to say the enforcement half was missing. The incident is
the bill.

These checks drive the shape ``install_organizations`` actually builds, because
the defect was that the shipped shape and the tested shape were different: the
one test that exercised enforcement constructed its own middleware with the
flag the installer never set.

Run: uv run hyper-test orgs_quota_enforced
"""

# hyper-test: db_isolated

import asyncio

from hyperdjango import HyperApp, Response
from hyperdjango.auth.sessions import SessionAuth, build_session_data
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.conf import get_setting
from hyperdjango.database import Database, get_db, set_db
from hyperdjango.guard import Require, guard
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs import (
    Enforcement,
    Limit,
    OrgPolicy,
    OrgService,
    Plan,
    PlanRegistry,
    drop_org_tables,
    ensure_org_meters,
    ensure_org_roles,
    ensure_org_tables,
    install_organizations,
    set_plan,
    uninstall_organizations,
)
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

USERNAME = "quota_probe_user"
SLUG = "quota-probe-org"
METER = "http_requests"
CAP = 2

POLICY = OrgPolicy(require_org=True, exempt_paths=("/login",))


def _registry(enforcement: Enforcement) -> PlanRegistry:
    registry = PlanRegistry()
    registry.register(
        Plan(
            name="capped",
            seats=5,
            entitlements=frozenset(),
            limits=(
                Limit(
                    "requests",
                    CAP,
                    enforcement=enforcement,
                    meter=METER,
                    dimension="requests",
                    period="monthly",
                ),
            ),
        ),
        default=True,
    )
    return registry


def _build(engine: MeterEngine, registry: PlanRegistry, **kwargs) -> HyperApp:
    """The application exactly as install_organizations wires it."""
    app = HyperApp(title="quota-probe", database=DB_URL)
    auth = SessionAuth(secret=get_setting("SESSION_SECRET"))
    app.use(auth)
    install_organizations(
        app,
        policy=POLICY,
        plans=registry,
        meter_engine=engine,
        mount_routes=False,
        **kwargs,
    )

    @app.post("/login")
    async def login(request):
        db = get_db()
        user = await User.objects.using(db).filter(username=USERNAME).first()
        session = await build_session_data(user.id, db, username=user.username)
        resp = Response.json({"ok": True})
        auth.login(resp, session, request)
        return resp

    @app.get("/work")
    @guard(Require.org_member())
    async def work(request):
        return {"ok": True}

    return app


async def _seed(db: Database, engine: MeterEngine) -> tuple[int, int]:
    """The organization a quota is declared on, built by the write authority.

    ``create_org`` is what a product calls, and it is what opens the meter
    accounts the rollup needs: the organization account a quota row hangs on
    and the member account a request meters against. A fixture that wrote the
    membership row itself would have to reproduce that link by hand, and would
    stop being the shape the enforcement path actually sees the moment the
    authority changed what it provisions.
    """
    await ensure_rbac_tables(db)
    await ensure_org_tables(db)
    await ensure_org_roles(db)
    user = await User.objects.create(
        username=USERNAME, email=f"{USERNAME}@example.test", password_hash="x"
    )
    # No registry: each test below declares the plan it is about, so the
    # organization starts unplanned rather than on whichever plan a registry
    # happened to make default.
    service = OrgService(db, POLICY, engine=engine)
    org = await service.create_org(user, SLUG, "Quota Probe Org")
    return user.id, org.id


def _statuses(app: HyperApp, n: int) -> list[int]:
    client = TestClient(app)
    client.post("/login")
    return [client.get("/work").status for _ in range(n)]


async def test_a_reject_cap_denies_through_the_shipped_installer(
    db: Database, engine: MeterEngine, org_id: int
) -> None:
    """The defect: this exact call served every request past the cap."""
    registry = _registry(Enforcement.REJECT)
    await set_plan(org_id, "capped", registry=registry, engine=engine, db=db)
    app = _build(engine, registry)
    try:
        statuses = _statuses(app, CAP + 4)
    finally:
        uninstall_organizations(app)

    check(
        f"the first {CAP} requests are served",
        statuses[:CAP] == [200] * CAP,
        f"statuses={statuses}",
    )
    check(
        "and every request past the cap is refused",
        set(statuses[CAP:]) == {429},
        f"statuses={statuses} — the quota row exists, the usage is exact, and "
        "the cap is not being read",
    )


async def test_the_refusal_says_when_to_try_again(
    db: Database, engine: MeterEngine, org_id: int
) -> None:
    """A quota is periodic, so there is a real answer, and a client needs it."""
    registry = _registry(Enforcement.REJECT)
    await set_plan(org_id, "capped", registry=registry, engine=engine, db=db)
    app = _build(engine, registry)
    try:
        client = TestClient(app)
        client.post("/login")
        for _ in range(CAP):
            client.get("/work")
        refused = client.get("/work")
    finally:
        uninstall_organizations(app)

    check("the refusal is a 429", refused.status == 429)
    retry_after = refused.headers.get("retry-after")
    check(
        "it carries Retry-After",
        retry_after is not None and int(retry_after) > 0,
        f"headers={dict(refused.headers)} — without it a client's only "
        "strategy is to keep asking",
    )
    check(
        "and the body names the limit rather than restating the action",
        "limit" in refused.text().lower(),
        refused.text(),
    )


async def test_a_warn_cap_still_allows(
    db: Database, engine: MeterEngine, org_id: int
) -> None:
    """Enforcement must mean what the plan says, not simply "deny at the cap"."""
    registry = _registry(Enforcement.WARN)
    await set_plan(org_id, "capped", registry=registry, engine=engine, db=db)
    app = _build(engine, registry)
    try:
        statuses = _statuses(app, CAP + 2)
    finally:
        uninstall_organizations(app)
    check(
        "a WARN limit is surfaced, not enforced",
        set(statuses) == {200},
        f"statuses={statuses} — WARN was turned into a denial",
    )


async def test_turning_enforcement_off_with_a_reject_cap_is_refused(
    db: Database, engine: MeterEngine
) -> None:
    """The silent-cap combination cannot be installed at all."""
    registry = _registry(Enforcement.REJECT)
    app = HyperApp(title="quota-probe-off", database=DB_URL)
    # A complete stack, so what this asserts is the quota refusal and not the
    # installer's ordering rule firing first.
    app.use(SessionAuth(secret=get_setting("SESSION_SECRET")))
    refused = ""
    try:
        install_organizations(
            app,
            policy=POLICY,
            plans=registry,
            meter_engine=engine,
            mount_routes=False,
            enforce_quotas=False,
        )
    except RuntimeError as exc:
        refused = str(exc)
    else:
        uninstall_organizations(app)

    check(
        "installing an unenforced REJECT cap is refused",
        bool(refused),
        "the cap would be written and never read, which is the defect",
    )
    check(
        "the refusal names the offending limit and both ways out",
        "capped.requests" in refused
        and "ORG_ENFORCE_QUOTAS" in refused
        and "WARN" in refused,
        refused,
    )


async def test_enforcement_off_is_allowed_when_nothing_declares_reject(
    db: Database, engine: MeterEngine
) -> None:
    """The refusal must be about the contradiction, not about the flag."""
    registry = _registry(Enforcement.WARN)
    app = HyperApp(title="quota-probe-warn-off", database=DB_URL)
    app.use(SessionAuth(secret=get_setting("SESSION_SECRET")))
    installed = True
    try:
        install_organizations(
            app,
            policy=POLICY,
            plans=registry,
            meter_engine=engine,
            mount_routes=False,
            enforce_quotas=False,
        )
    except RuntimeError:
        installed = False
    else:
        uninstall_organizations(app)
    check(
        "a registry with no REJECT limit installs with enforcement off",
        installed,
        "the guard is refusing a combination that is not contradictory",
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    engine = MeterEngine(db)
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await engine.ensure_tables()
        _user_id, org_id = await _seed(db, engine)
        await ensure_org_meters(engine)

        print("\n── the cap binds, through the shipped installer ──")
        await test_a_reject_cap_denies_through_the_shipped_installer(db, engine, org_id)
        await test_the_refusal_says_when_to_try_again(db, engine, org_id)

        print("\n── and means what the plan said ──")
        await db.execute("DELETE FROM hyper_meter_aggregates")
        await db.execute("DELETE FROM hyper_meter_events")
        await test_a_warn_cap_still_allows(db, engine, org_id)

        print("\n── the silent combination cannot be installed ──")
        await test_turning_enforcement_off_with_a_reject_cap_is_refused(db, engine)
        await test_enforcement_off_is_allowed_when_nothing_declares_reject(db, engine)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
