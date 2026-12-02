#!/usr/bin/env python3
# hyper-test: e2e
"""End-to-end organization scoping over real HTTP, on both dispatch paths.

Boots a small application wired exactly as an organization-aware product is —
``SessionAuth`` → ``OrgAPIKeyAuth`` → ``TenantMiddleware(make_org_resolver)`` →
guarded routes — and drives it twice: once through the native Zig server
(``AppRunner``, real sockets) and once through the in-process ASGI client. Both
runs assert the same decisions, because the whole value of the layer is that a
membership claim resolves identically whichever path served the request.

What the tour proves, on each path:

- a member with no claim acts in the session's active organization,
- a header claim on another membership scopes that request to it, with THAT
  organization's roles deciding the guard,
- an organization API key authenticates and scopes to its own organization,

and the four ways the layer refuses, each driven on BOTH paths:

- an anonymous request,
- a claim on an organization the caller does not belong to — refused, not
  quietly downgraded to the caller's own organization,
- a forged API key,
- a feature the organization's plan does not entitle.

Every decision is recorded per path and compared at the end, so a divergence
fails as a divergence rather than as two separate results that a reader has to
diff by eye.

The schema and the fixture come from ``hyper setup --drop --seed``, and the
fixture's memberships are written by ``OrgService`` — the layer's one write
authority — so what this runs against is what a product would actually have:
seat accounting, role grants and meter accounts included.

Usage:
    uv run hyper-test orgs_guarded_e2e
"""

import asyncio
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner, http_get, http_post  # noqa: E402

from hyperdjango import HyperApp  # noqa: E402
from hyperdjango.auth.sessions import SessionAuth, build_session_data  # noqa: E402
from hyperdjango.auth.user import User  # noqa: E402
from hyperdjango.conf import get_setting  # noqa: E402
from hyperdjango.database import Database, get_db, set_db  # noqa: E402
from hyperdjango.guard import Require, guard  # noqa: E402
from hyperdjango.metering import MeterEngine  # noqa: E402
from hyperdjango.mixins import TimestampMixin  # noqa: E402
from hyperdjango.models import Field  # noqa: E402
from hyperdjango.orgs import (  # noqa: E402
    Organization,
    OrgAPIKeyAuth,
    OrgAPIKeyMixin,
    OrgPolicy,
    OrgService,
    Plan,
    PlanRegistry,
    current_org,
    current_plan,
    ensure_org_roles,
    install_session_enrichment,
    make_org_resolver,
    register_org_requirements,
)
from hyperdjango.response import Response  # noqa: E402
from hyperdjango.signing import SigningKey  # noqa: E402
from hyperdjango.tenancy import TenantMiddleware  # noqa: E402
from hyperdjango.testing import TestClient  # noqa: E402
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)  # noqa: E402

PORT = TEST_PORTS["orgs_guarded"]
# env-boundary: suite-local database locator, the same one every e2e file
# resolves, not a framework configuration read.
DB_URL = isolated_database_url()

SELF = "test_orgs_guarded_e2e"
MEMBER = "orgs_e2e_member"
STRANGER = "orgs_e2e_stranger"
ACME = "e2e-acme"
GLOBEX = "e2e-globex"
INITECH = "e2e-initech"
KEY_TABLE = "orgs_guarded_e2e_keys"
FORGED_KEY = "sk_guard_" + "A" * 48

POLICY = OrgPolicy(direct_add=True, require_org=True, allow_switch=True)

# Two plans, so an entitlement can be both refused and granted in one tour:
# the caller's own organization is on the plan without it, and the one they
# claim by header is on the plan with it.
PLANS = PlanRegistry()
PLANS.register(Plan(name="free", seats=5, entitlements=frozenset()), default=True)
PLANS.register(Plan(name="pro", seats=5, entitlements=frozenset({"priority_support"})))


class GuardKey(OrgAPIKeyMixin, TimestampMixin):
    """The application's concrete organization key model."""

    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [SigningKey(secret="orgs-guarded-e2e-secret-0123456789", version=1)]
        key_display_prefix = "sk_guard_"

    id: int = Field(primary_key=True, auto=True)


# ── Application under test ───────────────────────────────────────────────────
app = HyperApp(title="orgs-guarded-fixture", database=DB_URL, debug=False)
auth = SessionAuth(secret=get_setting("SESSION_SECRET"))
install_session_enrichment(POLICY)
register_org_requirements()
app.use(auth)
app.use(OrgAPIKeyAuth(model=GuardKey))
app.use(TenantMiddleware(resolve_tenant=make_org_resolver(POLICY)))


@app.get("/_ready")
async def ready(request):
    return {"ok": True}


@app.post("/login")
async def login(request):
    db = get_db()
    user = await User.objects.using(db).filter(username=MEMBER).first()
    session = await build_session_data(user.id, db, username=user.username)
    resp = Response.json({"ok": True, "active_org_id": session["active_org_id"]})
    auth.login(resp, session, request)
    return resp


@app.get("/org")
@guard(Require.org_member())
async def whoami(request):
    org = current_org()
    return {"org_id": org.tenant_id, "roles": sorted(request.user.org_roles)}


@app.get("/org/admin")
@guard(Require.org_role("owner"))
async def owner_only(request):
    return {"org_id": current_org().tenant_id}


@app.get("/org/support")
@guard(Require.org_member())
async def support(request):
    """A feature the organization's plan has to entitle.

    Entitlements are plan flags rather than roles, so this route locks and
    unlocks with the subscription and with nothing else.
    """
    org_id = current_org().tenant_id
    plan = await current_plan(org_id, PLANS, db=get_db())
    if not plan.has("priority_support"):
        return Response.json(
            {"detail": f"the {plan.name!r} plan does not include priority support"},
            status=403,
        )
    return {"org_id": org_id, "plan": plan.name}


@app.get("/key/org")
async def key_org(request):
    """What organization an API-key caller resolved to, or none."""
    principal = request.api_principal
    org = current_org()
    return {
        "via": None if principal is None else principal.via,
        "org_id": None if org is None else org.tenant_id,
    }


# ── Fixture ──────────────────────────────────────────────────────────────────


async def seed(db) -> None:
    """The rows ``hyper setup --seed`` creates, through the write authority.

    Every membership here is one ``OrgService`` wrote, so the fixture carries
    what a real organization carries — the owner's role grant, the seat
    accounting, the meter accounts — instead of a bare row that happens to have
    the right two columns.
    """
    set_db(db)
    await ensure_org_roles(db)
    engine = MeterEngine(db)
    await engine.ensure_tables()

    member = await User.objects.using(db).create(
        username=MEMBER, email=f"{MEMBER}@example.test", password_hash="x"
    )
    stranger = await User.objects.using(db).create(
        username=STRANGER, email=f"{STRANGER}@example.test", password_hash="x"
    )

    service = OrgService(db, POLICY, registry=PLANS, engine=engine)
    # Acme is the member's own organization: they own it, so the role guard
    # passes there, and it stays on the default plan so the entitlement is
    # refused there.
    await service.create_org(member, ACME, "E2E Acme")
    # Globex belongs to somebody else, who adds the member as a plain member
    # and puts it on the plan that entitles priority support. The same caller
    # therefore holds a role in one organization and not the other, and an
    # entitlement in one and not the other.
    globex = await service.create_org(stranger, GLOBEX, "E2E Globex")
    await service.add_member(stranger, globex, member)
    await service.set_plan(stranger, globex, "pro")
    # Initech is the organization the member does not belong to at all.
    await service.create_org(stranger, INITECH, "E2E Initech")


def _child_env() -> dict[str, str]:
    """The environment a child process needs to import this file by name."""
    scripts_dir = str(Path(__file__).resolve().parent)
    # env-boundary: making this file importable in a subprocess is a process
    # invocation concern, not a framework configuration read.
    existing = os.environ.get("PYTHONPATH", "")
    env = dict(os.environ)
    env["PYTHONPATH"] = scripts_dir + (os.pathsep + existing if existing else "")
    env["DATABASE_URL"] = DB_URL
    return env


def provision() -> None:
    hyper_setup(f"{SELF}:app", seed=f"{SELF}:seed", drop=True, env=_child_env())


async def mint_key() -> tuple[Database, str]:
    """Open the organization key the tour calls with, scoped to Acme."""
    db = Database(DB_URL, max_size=3)
    await db.connect()
    set_db(db)
    member = await User.objects.using(db).filter(username=MEMBER).first()
    acme = await Organization.objects.using(db).filter(slug=ACME).first()
    result = await GuardKey.generate(
        org_id=acme.id, created_by_user_id=member.id, name="tour", scopes="read"
    )
    return db, result.raw_key


# ── One tour, two dispatch paths ─────────────────────────────────────────────


@dataclass(slots=True)
class Answer:
    """One request's outcome, reduced to what the tour compares."""

    status: int
    body: dict[str, object] | None = None


@dataclass(slots=True)
class Dispatch:
    """A dispatch path, as the three calls the tour needs of it."""

    name: str
    login: object
    authed_get: object
    anon_get: object
    answers: dict[str, Answer] = field(default_factory=dict)

    def record(self, key: str, answer: Answer) -> Answer:
        self.answers[key] = answer
        return answer


def run_tour(path: Dispatch, raw_key: str) -> None:
    """Drive every decision through one dispatch path."""
    print(f"\n── {path.name} ──")
    name = path.name

    anonymous = path.record("anonymous", path.anon_get("/org", {}))
    check(
        f"[{name}] an anonymous request is refused",
        anonymous.status in (401, 403),
        str(anonymous.status),
    )

    acme_id = path.login()
    check(f"[{name}] login materializes an active organization", acme_id is not None)

    active = path.record("active", path.authed_get("/org", {}))
    check(
        f"[{name}] no claim acts in the active organization",
        active.status == 200 and active.body["org_id"] == acme_id,
        f"{active.status} {active.body}",
    )
    check(
        f"[{name}] active-organization roles are materialized",
        active.status == 200 and "owner" in active.body["roles"],
        str(active.body),
    )

    claimed = path.record("claim_slug", path.authed_get("/org", {"x-org-id": GLOBEX}))
    globex_id = claimed.body["org_id"] if claimed.status == 200 else None
    check(
        f"[{name}] a claim on another membership scopes that request",
        claimed.status == 200 and globex_id != acme_id,
        f"{claimed.status} {claimed.body}",
    )

    by_id = path.record(
        "claim_id", path.authed_get("/org", {"x-org-id": str(globex_id)})
    )
    check(
        f"[{name}] the same claim by numeric id resolves identically",
        by_id.status == 200 and by_id.body["org_id"] == globex_id,
        f"{by_id.status} {by_id.body}",
    )

    nonmember = path.record(
        "nonmember_claim", path.authed_get("/org", {"x-org-id": INITECH})
    )
    check(
        f"[{name}] a non-member claim is denied",
        nonmember.status == 403,
        str(nonmember.status),
    )

    owner_here = path.record("role_granted", path.authed_get("/org/admin", {}))
    check(
        f"[{name}] the role guard passes in the organization holding the role",
        owner_here.status == 200 and owner_here.body["org_id"] == acme_id,
        f"{owner_here.status} {owner_here.body}",
    )

    owner_there = path.record(
        "role_denied", path.authed_get("/org/admin", {"x-org-id": GLOBEX})
    )
    check(
        f"[{name}] the role guard denies in an organization without the role",
        owner_there.status == 403,
        str(owner_there.status),
    )

    locked = path.record("entitlement_locked", path.authed_get("/org/support", {}))
    check(
        f"[{name}] a feature the plan does not entitle is refused",
        locked.status == 403,
        f"{locked.status} {locked.body}",
    )

    unlocked = path.record(
        "entitlement_unlocked", path.authed_get("/org/support", {"x-org-id": GLOBEX})
    )
    check(
        f"[{name}] the same feature is served where the plan entitles it",
        unlocked.status == 200 and unlocked.body["plan"] == "pro",
        f"{unlocked.status} {unlocked.body}",
    )

    keyed = path.record("api_key", path.anon_get("/key/org", {"x-api-key": raw_key}))
    check(
        f"[{name}] an organization key scopes the request to its organization",
        keyed.status == 200
        and keyed.body["via"] == "api_key"
        and keyed.body["org_id"] == acme_id,
        f"{keyed.status} {keyed.body}",
    )

    forged = path.record(
        "forged_key", path.anon_get("/key/org", {"x-api-key": FORGED_KEY})
    )
    check(
        f"[{name}] a forged key is refused",
        forged.status == 401,
        f"{forged.status} {forged.body}",
    )


# ── The two paths ────────────────────────────────────────────────────────────


def native_path(base: str) -> Dispatch:
    cookies: dict[str, str] = {}

    def _answer(url: str, headers: dict[str, str]) -> Answer:
        resp = http_get(url, headers=headers)
        try:
            return Answer(resp.status, json.loads(resp.body))
        except ValueError:
            return Answer(resp.status, None)

    def login_fn() -> int:
        resp = http_post(f"{base}/login", body={})
        cookies.update(resp.cookies)
        return resp.json["active_org_id"]

    def authed_get(path: str, extra: dict[str, str]) -> Answer:
        headers = dict(extra)
        headers["cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
        return _answer(f"{base}{path}", headers)

    def anon_get(path: str, extra: dict[str, str]) -> Answer:
        return _answer(f"{base}{path}", dict(extra))

    return Dispatch("native", login_fn, authed_get, anon_get)


def asgi_path() -> Dispatch:
    client = TestClient(app)
    anon = TestClient(app)

    def _answer(resp) -> Answer:
        try:
            return Answer(resp.status, resp.json())
        except ValueError:
            return Answer(resp.status, None)

    def login_fn() -> int:
        return client.post("/login").json()["active_org_id"]

    def authed_get(path: str, extra: dict[str, str]) -> Answer:
        return _answer(client.get(path, headers=extra))

    def anon_get(path: str, extra: dict[str, str]) -> Answer:
        return _answer(anon.get(path, headers=extra))

    return Dispatch("asgi", login_fn, authed_get, anon_get)


def main() -> bool:
    print("=" * 64)
    print("Organization resolver + guards, native and ASGI")
    print("=" * 64)
    provision()
    db, raw_key = asyncio.run(mint_key())
    try:
        env = _child_env()
        with AppRunner(
            f"{SELF}:app",
            port=PORT,
            readiness_path="/_ready",
            env={"PYTHONPATH": env["PYTHONPATH"], "DATABASE_URL": DB_URL},
        ) as runner:
            native = native_path(f"http://{runner.host}:{runner.port}")
            run_tour(native, raw_key)

        asgi = asgi_path()
        run_tour(asgi, raw_key)
    finally:
        asyncio.run(db.disconnect())

    print("\n── parity ──")
    for key in sorted(native.answers):
        left = native.answers[key]
        right = asgi.answers.get(key)
        check(
            f"native and ASGI agree on {key}",
            right is not None and left.status == right.status,
            f"native={left.status} asgi={right and right.status}",
        )
    return finish()


if __name__ == "__main__":
    run_main(main)
