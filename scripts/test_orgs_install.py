# hyper-test: db_isolated
"""One-call installation of the organizational layer.

``install_organizations`` is the whole public on-ramp, so what it wires and what
it refuses is the contract:

  1. The middleware it installs, and their exact order — SessionAuth,
     OrgAPIKeyAuth, TenantMiddleware, MeteringMiddleware — because every one of
     them reads what the previous one established
  2. The ordering is ENFORCED: installing with no SessionAuth on the stack is
     refused, and so is installing twice onto one application
  2b. It exempts the onboarding routes it mounts from ``require_org`` — an
     invitee with no organization can reach them, everything else stays
     fail-closed — without modifying the policy the application passed in
  3. Its startup hook creates the organization tables, the seeded role
     templates and the API-key table with its indexes
  4. Login materializes membership into the session, and a request is scoped to
     the caller's organization with the guard requirements attached
  5. An application that never calls it carries no organization middleware and
     serves requests whose ``api_principal`` is None — the zero-cost claim
  6. ``uninstall_organizations`` takes the installation back out again
  7. Every public name in ``hyperdjango.orgs.__all__`` is documented in
     docs/organizations.md, and every Python sample in that document parses

Run: uv run hyper-test orgs_install
"""

import ast
import asyncio
import inspect
import re
from pathlib import Path

from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

DOC = Path(__file__).resolve().parent.parent / "docs" / "organizations.md"
KEY_TABLE = "orgs_install_test_keys"
USERNAME = "orgs_install_owner"

_CODE_BLOCK = re.compile(r"```python\n(.*?)```", re.DOTALL)


async def _table_exists(db, name: str) -> bool:
    return bool(await db.query_val("SELECT to_regclass($1) IS NOT NULL", name))


def _installed_resolver(app):
    """The tenant resolver the installation put on ``app``."""
    from hyperdjango.tenancy import TenantMiddleware

    for mw in app._middleware._middleware:
        if isinstance(mw, TenantMiddleware):
            return mw.resolve_tenant
    raise AssertionError("no TenantMiddleware was installed")


def _no_org_request(path: str):
    """A request from an authenticated user who belongs to no organization."""
    from hyperdjango.auth.user import SessionUser
    from hyperdjango.request import Request

    request = Request(method="GET", path=path, headers={})
    request.user = SessionUser(
        {
            "id": 1,
            "username": "homeless",
            "orgs": [],
            "active_org_id": None,
            "org_roles": [],
            "org_permissions": [],
        }
    )
    request.api_principal = None
    return request


def _raises(fn) -> Exception | None:
    """Call ``fn`` and return the exception it raised, or None."""
    try:
        fn()
    except Exception as exc:
        return exc
    return None


async def _resolved(resolve, request):
    """What the installed resolver answers, or the exception it raised.

    The installer wires ``OrgResolver.resolve_or_lookup``, which is a
    coroutine function, because a claim on a membership the session cap left
    out is resolved with one database read. Awaited here rather than assumed,
    so this drives whatever the installer actually installed.
    """
    try:
        result = resolve(request)
        return await result if inspect.isawaitable(result) else result
    except Exception as exc:
        return exc


async def run_tests() -> None:
    from hyperdjango import HyperApp
    from hyperdjango.admin import HyperAdmin
    from hyperdjango.auth.permissions import PermissionChecker
    from hyperdjango.auth.sessions import SessionAuth, build_session_data
    from hyperdjango.auth.user import (
        User,
        drop_rbac_tables,
        ensure_rbac_tables,
    )
    from hyperdjango.conf import get_setting
    from hyperdjango.database import Database, set_db
    from hyperdjango.guard import Require, guard
    from hyperdjango.metering import MeterEngine, MeteringMiddleware
    from hyperdjango.mixins import TimestampMixin
    from hyperdjango.models import Field
    from hyperdjango.orgs import (
        Membership,
        OrgAPIKeyAuth,
        OrgAPIKeyMixin,
        OrgPolicy,
        OrgService,
        Plan,
        PlanRegistry,
        current_org,
        drop_org_tables,
        install_organizations,
        role_group_name,
        uninstall_organizations,
    )
    from hyperdjango.orgs import __all__ as ORG_EXPORTS
    from hyperdjango.response import Response
    from hyperdjango.signing import SigningKey
    from hyperdjango.tenancy import TenantMiddleware, TenantResolutionError
    from hyperdjango.testing import TestClient

    class InstallKey(OrgAPIKeyMixin, TimestampMixin):
        """The application's concrete organization key model."""

        class Meta:
            table = KEY_TABLE

        class TokenConfig:
            keys = [SigningKey(secret="orgs-install-test-secret-0123456789", version=1)]
            key_display_prefix = "sk_oit_"

        id: int = Field(primary_key=True, auto=True)

    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    engine = MeterEngine(db)

    plans = PlanRegistry()
    plans.register(Plan(name="team", seats=0, entitlements=frozenset()), default=True)
    policy = OrgPolicy(require_org=False, allow_switch=True)

    app = HyperApp(title="orgs-install-fixture", database=DB_URL)
    app._db = db
    auth = SessionAuth(secret=get_setting("SESSION_SECRET"))

    plain = HyperApp(title="orgs-uninstalled-fixture", database=DB_URL)
    plain._db = db
    plain.use(SessionAuth(secret=get_setting("SESSION_SECRET")))

    @plain.get("/probe")
    async def plain_probe(request):
        return {
            "principal": request.api_principal is None,
            "org": current_org() is None,
        }

    try:
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)

        # ── Ordering enforcement ─────────────────────────────────────────
        print("\n── Ordering enforcement ──")
        bare = HyperApp(title="orgs-bare-fixture", database=DB_URL)
        bare._db = db
        refusal = _raises(lambda: install_organizations(bare, plans=plans))
        check(
            "installing with no SessionAuth is refused",
            isinstance(refusal, RuntimeError) and "SessionAuth" in str(refusal),
            str(refusal),
        )
        check(
            "the refusal leaves the application untouched",
            bare._middleware._middleware == [],
        )

        bare.use(SessionAuth(secret=get_setting("SESSION_SECRET")))
        bare.use(TenantMiddleware(resolve_tenant=lambda request: None))
        refusal = _raises(lambda: install_organizations(bare, plans=plans))
        check(
            "an application that already scopes tenants itself is refused",
            isinstance(refusal, RuntimeError) and "TenantMiddleware" in str(refusal),
            str(refusal),
        )

        # ── Installation ─────────────────────────────────────────────────
        print("\n── Installation ──")
        app.use(auth)
        admin = HyperAdmin(app, prefix="/admin", secret_key="orgs-install-admin-secret")
        service = install_organizations(
            app,
            policy=policy,
            plans=plans,
            api_key_model=InstallKey,
            meter_engine=engine,
            admin=admin,
        )
        registered = [config.name for config in admin._models.values()]
        check(
            "the organization models are registered on the admin site",
            {"Organization", "Membership", "SubscriptionPeriod", "InstallKey"}
            <= set(registered),
            str(registered),
        )
        check(
            "install_organizations returns the write authority",
            isinstance(service, OrgService),
        )
        # One effective policy is built at install and used everywhere: the
        # shape the application wrote, plus the exemptions the routes this call
        # mounts need in order to be reachable by a user with no organization.
        effective = service.policy
        check(
            "the service carries the installed shape",
            effective.membership is policy.membership
            and effective.signup is policy.signup
            and effective.require_org == policy.require_org
            and effective.allow_switch == policy.allow_switch,
        )
        check(
            "the installer exempts its own onboarding routes from require_org",
            effective.exempt_paths
            == (
                "/api/orgs/",
                "/api/invites/",
                "/api/org-deletions/",
                "/api/org-exports/",
            ),
            str(effective.exempt_paths),
        )
        check(
            "the policy the application passed in is left untouched",
            policy.exempt_paths == (),
            str(policy.exempt_paths),
        )

        check("the service carries the plan registry", service.registry is plans)
        check(
            "the service carries the API-key model", service.api_key_model is InstallKey
        )

        order = [type(mw).__name__ for mw in app._middleware._middleware]
        check(
            "middleware order is SessionAuth, OrgAPIKeyAuth, TenantMiddleware, MeteringMiddleware",
            order
            == [
                "SessionAuth",
                "OrgAPIKeyAuth",
                "TenantMiddleware",
                "MeteringMiddleware",
            ],
            str(order),
        )
        installed = app._middleware._middleware
        check(
            "the key middleware carries the application's model",
            isinstance(installed[1], OrgAPIKeyAuth)
            and installed[1].model is InstallKey,
        )
        check(
            "the metering middleware carries the application's engine",
            isinstance(installed[3], MeteringMiddleware)
            and installed[3].engine is engine,
        )

        refusal = _raises(lambda: install_organizations(app, plans=plans))
        check(
            "installing twice is refused",
            isinstance(refusal, RuntimeError) and "already" in str(refusal),
            str(refusal),
        )
        check(
            "the refused second install adds no middleware",
            len(app._middleware._middleware) == 4,
        )

        check("Require.org_member is registered", callable(Require.org_member))
        check("Require.org_role is registered", callable(Require.org_role))
        check("Require.org_permission is registered", callable(Require.org_permission))

        # ── Startup ──────────────────────────────────────────────────────
        print("\n── Startup ──")
        for hook in app._on_startup:
            await hook()

        check(
            "the organization table exists",
            await _table_exists(db, "hyper_organizations"),
        )
        check(
            "the membership table exists", await _table_exists(db, "hyper_memberships")
        )
        check(
            "the subscription table exists",
            await _table_exists(db, "hyper_subscription_periods"),
        )
        check("the API-key table exists", await _table_exists(db, KEY_TABLE))
        check(
            "the metering tables exist", await _table_exists(db, "hyper_meter_accounts")
        )

        checker = PermissionChecker(db)
        seeded = []
        for role in ("owner", "admin", "member", "billing"):
            template = role_group_name(role)
            if await checker.get_group_by_name(template, tenant=None) is not None:
                seeded.append(role)
        check(
            "startup seeds the four role templates",
            seeded == ["owner", "admin", "member", "billing"],
            str(seeded),
        )

        for hook in app._on_startup:
            await hook()
        check(
            "the startup hook is idempotent",
            await _table_exists(db, "hyper_memberships"),
        )

        # ── A scoped request ─────────────────────────────────────────────
        print("\n── A scoped request ──")
        owner = await User.objects.create(
            username=USERNAME, email=f"{USERNAME}@example.test", password_hash="x"
        )
        org = await service.create_org(owner, "install-acme", "Install Acme")
        check(
            "the write authority creates an organization with its owner membership",
            await Membership.objects.filter(user_id=owner.id, org_id=org.id).first()
            is not None,
        )

        @app.post("/login")
        async def login(request):
            session = await build_session_data(owner.id, db, username=owner.username)
            response = Response.json(
                {
                    "orgs": session["orgs"],
                    "active_org_id": session["active_org_id"],
                    "org_roles": session["org_roles"],
                }
            )
            auth.login(response, session, request)
            return response

        @app.get("/scoped")
        @guard(Require.org_role("owner"))
        async def scoped(request):
            resolved = current_org()
            return {
                "org_id": resolved.tenant_id,
                "tenant_kind": resolved.kind,
                "principal": request.api_principal is None,
            }

        client = TestClient(app)
        logged_in = client.post("/login")
        body = logged_in.json()
        check(
            "login materializes the membership into the session",
            [entry["id"] for entry in body["orgs"]] == [org.id],
            str(body["orgs"]),
        )
        check(
            "login materializes the active organization and its roles",
            body["active_org_id"] == org.id and "owner" in body["org_roles"],
            str(body),
        )

        scoped_response = client.get("/scoped")
        scoped_body = scoped_response.json() if scoped_response.ok else {}
        check(
            "a request is scoped to the caller's organization",
            scoped_response.status == 200
            and scoped_body["org_id"] == org.id
            and scoped_body["tenant_kind"] == "org",
            f"{scoped_response.status} {scoped_response.text()}",
        )
        check(
            "a session request carries no API-key principal",
            scoped_body.get("principal") is True,
        )

        # ── Mounted routes ───────────────────────────────────────────────
        print("\n── Mounted routes ──")
        mounted = [
            r.pattern for r in app.router.routes() if r.pattern.startswith("/api")
        ]
        check(
            "the built-in routes are mounted under the prefix",
            "/api/orgs/" in mounted,
            str(mounted),
        )
        listing = client.get("/api/orgs/")
        listed = listing.json() if listing.ok else {}
        check(
            "a mounted route answers with the caller's memberships",
            listing.status == 200
            and [entry["id"] for entry in listed["orgs"]] == [org.id],
            f"{listing.status} {listing.text()}",
        )

        # ── An application without organizations ─────────────────────────
        print("\n── An application without organizations ──")
        plain_order = [type(mw).__name__ for mw in plain._middleware._middleware]
        check(
            "an uninstalled application carries no organization middleware",
            plain_order == ["SessionAuth"],
            str(plain_order),
        )
        probe = TestClient(plain).get("/probe").json()
        check(
            "its requests carry no API-key principal",
            probe["principal"] is True,
        )
        check("its requests are scoped to no organization", probe["org"] is True)

        # ── An application that never connected its own pool ─────────────
        print("\n── An application that never connected its own pool ──")
        # No `_db` handed over and no explicit connect: exactly what an
        # in-process TestClient application is, since the pool is opened by the
        # server lifespan a TestClient never runs. The service must still write
        # — it resolves the database at each use and falls through to get_db(),
        # the authority the ORM uses — instead of 500ing "Database not
        # connected" on the first organization read.
        lazy_app = HyperApp(title="orgs-lazy-db-fixture", database=DB_URL)
        lazy_auth = SessionAuth(secret=get_setting("SESSION_SECRET"))
        lazy_app.use(lazy_auth)
        lazy_service = install_organizations(
            lazy_app, policy=policy, plans=plans, mount_routes=False
        )
        check(
            "the installer does not capture an unopened pool",
            lazy_app._db is not None and not lazy_app._db.is_connected,
            repr(lazy_app._db),
        )
        check(
            "the service resolves a connected database anyway",
            lazy_service.db.is_connected,
            repr(lazy_service.db),
        )
        for hook in lazy_app._on_startup:
            await hook()

        @lazy_app.post("/login")
        async def lazy_login(request):
            session = await build_session_data(
                owner.id, lazy_service.db, username=owner.username
            )
            response = Response.json({"active_org_id": session["active_org_id"]})
            lazy_auth.login(response, session, request)
            return response

        @lazy_app.get("/scoped")
        @guard(Require.org_role("owner"))
        async def lazy_scoped(request):
            return {"org_id": current_org().tenant_id}

        lazy_client = TestClient(lazy_app)
        lazy_logged_in = lazy_client.post("/login")
        check(
            "login works with no explicit connect",
            lazy_logged_in.status == 200
            and lazy_logged_in.json()["active_org_id"] == org.id,
            f"{lazy_logged_in.status} {lazy_logged_in.text()}",
        )
        lazy_scoped_response = lazy_client.get("/scoped")
        check(
            "a scoped request is served with no explicit connect",
            lazy_scoped_response.status == 200
            and lazy_scoped_response.json()["org_id"] == org.id,
            f"{lazy_scoped_response.status} {lazy_scoped_response.text()}",
        )
        uninstall_organizations(lazy_app)

        # ── Uninstall ────────────────────────────────────────────────────
        print("\n── Uninstall ──")
        check(
            "uninstall_organizations reports the installation it removed",
            uninstall_organizations(app),
        )
        remaining = [type(mw).__name__ for mw in app._middleware._middleware]
        check(
            "the organization middleware is gone",
            remaining == ["SessionAuth"],
            str(remaining),
        )
        check("the startup hook is gone", app._on_startup == [])
        check(
            "uninstalling an application that has none reports nothing",
            uninstall_organizations(app) is False,
        )

        # ── The exemptions are what actually resolves ────────────────────
        # Not merely recorded on the policy: the installed tenant middleware
        # answers with them. Proven on a fresh application whose policy really
        # requires an organization, since that is the only configuration where
        # the exemption changes an answer. Last, because installation rebinds
        # the process-wide session enricher.
        print("\n── Onboarding exemptions ──")
        strict_app = HyperApp(title="orgs-strict-fixture", database=DB_URL)
        strict_app._db = db
        strict_app.use(SessionAuth(secret=get_setting("SESSION_SECRET")))
        install_organizations(
            strict_app,
            policy=OrgPolicy(require_org=True),
            plans=plans,
            routes_prefix="/api",
        )
        resolve = _installed_resolver(strict_app)
        check(
            "under require_org the mounted invite route stays reachable",
            await _resolved(resolve, _no_org_request("/api/invites/accept")) is None,
        )
        check(
            "under require_org the mounted create-organization route stays reachable",
            await _resolved(resolve, _no_org_request("/api/orgs/")) is None,
        )
        denial = await _resolved(resolve, _no_org_request("/api/projects"))
        check(
            "every other path stays fail-closed",
            isinstance(denial, TenantResolutionError),
            repr(denial),
        )
        # The exemption is anchored at a path boundary: a route whose name
        # merely begins with an exempt one is not open.
        sibling = await _resolved(resolve, _no_org_request("/api/orgs-backdoor"))
        check(
            "and a sibling of an exempt prefix is not exempt either",
            isinstance(sibling, TenantResolutionError),
            repr(sibling),
        )
        uninstall_organizations(strict_app)

        # ── Documentation ────────────────────────────────────────────────
        print("\n── Documentation ──")
        doc = DOC.read_text(encoding="utf-8") if DOC.exists() else ""
        check("docs/organizations.md exists", doc != "")
        undocumented = [name for name in ORG_EXPORTS if name not in doc]
        check(
            "every public name is documented",
            undocumented == [],
            str(undocumented),
        )
        bad_samples = []
        for index, block in enumerate(_CODE_BLOCK.findall(doc)):
            try:
                ast.parse(block)
            except SyntaxError as exc:
                bad_samples.append(f"block {index}: {exc}")
        check("every Python sample parses", bad_samples == [], str(bad_samples))

    finally:
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
