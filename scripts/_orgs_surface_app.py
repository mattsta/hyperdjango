"""Shared fixture for the organization client-surface detectors.

Not a test file (the leading underscore keeps the runner from collecting it).
Each ``scripts/test_orgs_surface_*.py`` detector builds the same thing: a
database with the RBAC, organization, metering and key tables, and an
application wired the way a product wires the layer — ``SessionAuth`` then
``install_organizations`` with the built-in routes mounted under ``/api`` — so
the checks drive the real installed path, claim paths and exemptions included,
through ``TestClient``.

A ``/_login`` route establishes a session for a named user; it sits under the
exempt ``/api/invites/`` prefix's sibling ``/_login``, which the policies here
exempt explicitly.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from hyperdjango import HyperApp
from hyperdjango import performance as perf_module
from hyperdjango.auth.sessions import SessionAuth, build_session_data
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.middleware.ordering import IdentityEstablisher
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.orgs import install_organizations, uninstall_organizations
from hyperdjango.orgs.api_keys import OrgAPIKeyMixin
from hyperdjango.orgs.models import drop_org_tables, ensure_org_tables
from hyperdjango.orgs.plans import PlanRegistry, invalidate_plan_cache
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.orgs.service import OrgService, ensure_org_roles
from hyperdjango.response import Response
from hyperdjango.signing import SigningKey
from hyperdjango.testing import TestClient

KEY_TABLE = "orgs_surface_keys"
LOGIN_PATH = "/_login"
SESSION_SECRET = "orgs-surface-session-secret-0123456789abcdef"


class SurfaceKey(OrgAPIKeyMixin, TimestampMixin):
    """The concrete organization key model every surface detector shares."""

    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [SigningKey(secret="orgs-surface-key-secret-0123456789", version=1)]
        key_display_prefix = "sk_surface_"

    id: int = Field(primary_key=True, auto=True)


@dataclass(slots=True)
class Surface:
    """One installed application and the write authority it returned."""

    app: HyperApp
    service: OrgService
    db: Database

    def client(self, username: str | None = None) -> TestClient:
        """A client, signed in as ``username`` when one is named."""
        client = TestClient(self.app)
        if username is not None:
            resp = client.post(LOGIN_PATH, json={"username": username})
            if resp.status != 200:
                raise RuntimeError(f"login as {username} failed: {resp.text()}")
        return client

    def key_client(self, raw_key: str) -> TestClient:
        """A client that presents ``raw_key`` on every request."""
        client = TestClient(self.app)
        client.set_auth(raw_key)
        return client

    def close(self) -> None:
        uninstall_organizations(self.app)


async def open_database(url: str) -> Database:
    """A connected pool, installed as the process database, with every table
    the layer reads created from its models (dropped first)."""
    db = Database(url, max_size=6)
    await db.connect()
    set_db(db)
    await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
    await drop_org_tables(db)
    await drop_rbac_tables(db)
    await ensure_rbac_tables(db)
    await ensure_org_tables(db)
    await MeterEngine(db).ensure_tables()
    await create_table_for_model(SurfaceKey, db=db)
    await ensure_org_roles(db)
    invalidate_plan_cache()
    return db


async def close_database(db: Database) -> None:
    await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
    await drop_org_tables(db)
    await drop_rbac_tables(db)
    await db.disconnect()


def build_surface(
    db: Database,
    policy: OrgPolicy,
    *,
    plans: PlanRegistry | None = None,
    identities: tuple[IdentityEstablisher, ...] = (),
    **install: object,
) -> Surface:
    """An application with ``SessionAuth`` and the organization layer
    installed exactly as a product installs it, plus a login route.
    ``identities`` are registered after the session and before the
    organization layer, where ``use_web_stack(identities=...)`` puts them."""
    # The application names the same database; its own pool is never opened
    # (TestClient runs no lifespan), so the service resolves to the process
    # database ``open_database`` installed.
    app = HyperApp(title="orgs-surface-fixture", database=db.url, debug=False)
    auth = SessionAuth(secret=SESSION_SECRET)
    app.use(auth)
    for identity in identities:
        app.use(identity)
    service = install_organizations(
        app,
        policy=policy.with_exempt_paths(LOGIN_PATH),
        plans=plans,
        api_key_model=SurfaceKey,
        **install,
    )

    @app.post(LOGIN_PATH)
    async def login(request):
        """Establish a session for the named user."""
        body = await request.json()
        user = await User.objects.using(db).filter(username=body["username"]).first()
        session = await build_session_data(
            user.id, db, id=user.id, username=user.username
        )
        response = Response.json(
            {"user_id": user.id, "active_org_id": session["active_org_id"]}
        )
        auth.login(response, session, request)
        return response

    return Surface(app=app, service=service, db=db)


async def make_user(username: str, *, superuser: bool = False) -> User:
    return await User.objects.create(
        username=username,
        email=f"{username}@example.test",
        password_hash="x",
        is_superuser=superuser,
    )


@dataclass(slots=True)
class Statements:
    """Every statement the ``Database`` boundary issues while installed.

    Installed as the performance hook, which every query method reports to,
    so the count is what the call asked PostgreSQL for.
    """

    sql: list[str] = field(default_factory=list)

    def record_query(self, sql: str, _ms: float) -> None:
        self.sql.append(sql)


async def counted[T](call: Callable[[], Awaitable[T]]) -> tuple[int, T]:
    """How many statements ``call`` issued, and what it returned."""
    counter = Statements()
    perf_module._perf_middleware = counter
    try:
        result = await call()
    finally:
        perf_module._perf_middleware = None
    return len(counter.sql), result
