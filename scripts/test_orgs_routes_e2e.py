#!/usr/bin/env python3
# hyper-test: e2e
"""The organization JSON API over real HTTP, on both dispatch paths.

Boots an application wired the way an organization-aware product is —
``SessionAuth`` → ``OrgAPIKeyAuth`` → ``TenantMiddleware(make_org_resolver)``
→ the mounted ``orgs_router`` — and drives one full product journey against it:

    log in → create an organization → invite a second user → accept →
    switch between the two organizations → mint an API key → read usage

The same journey runs twice, once through the native Zig server over real
sockets and once through the in-process ASGI client, and every status and body
is asserted identically on both. That is the whole point: an organization claim,
a slug/tenant mismatch and a session re-issued by a switch must decide the same
way whichever server answered the request.

The schema and the two users come from ``hyper setup --drop --seed``, the
way an operator provisions them, and each dispatch path works in its own
organizations rather than sharing rows with the other, so neither run depends
on the other having cleaned up after itself.

Usage:
    uv run hyper-test orgs_routes_e2e
"""

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner, _http_request  # noqa: E402

from hyperdjango import HyperApp  # noqa: E402
from hyperdjango.auth.sessions import SessionAuth, build_session_data  # noqa: E402
from hyperdjango.auth.user import User  # noqa: E402
from hyperdjango.database import get_db  # noqa: E402
from hyperdjango.metering import DimensionSpec, MeterEngine  # noqa: E402
from hyperdjango.mixins import TimestampMixin  # noqa: E402
from hyperdjango.models import Field  # noqa: E402
from hyperdjango.orgs.api_keys import OrgAPIKeyAuth, OrgAPIKeyMixin  # noqa: E402
from hyperdjango.orgs.guard import register_org_requirements  # noqa: E402
from hyperdjango.orgs.metering import member_account  # noqa: E402
from hyperdjango.orgs.plans import Plan, PlanRegistry  # noqa: E402
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode  # noqa: E402
from hyperdjango.orgs.resolver import make_org_resolver  # noqa: E402
from hyperdjango.orgs.routes import orgs_router  # noqa: E402
from hyperdjango.orgs.service import OrgService, ensure_org_roles  # noqa: E402
from hyperdjango.orgs.session import install_session_enrichment  # noqa: E402
from hyperdjango.response import Response  # noqa: E402
from hyperdjango.signing import SigningKey  # noqa: E402
from hyperdjango.tenancy import TenantMiddleware  # noqa: E402
from hyperdjango.testing import TestClient  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.reads import field  # noqa: E402

PORT = TEST_PORTS["orgs_routes"]
SELF = "test_orgs_routes_e2e"
DB_URL = isolated_database_url()

FOUNDER = "orgs_routes_e2e_founder"
JOINER = "orgs_routes_e2e_joiner"
# One founder and one joiner PER dispatch path. Each path works in its own
# organizations, and the organization a login lands in is the member's default
# — the first one they created — so sharing a user between the two runs would
# leave the second one acting in the first one's organization.
DISPATCH_PATHS = ("native", "asgi")
KEY_TABLE = "orgs_routes_e2e_keys"
METER = "orgs_routes_e2e_requests"

POLICY = OrgPolicy(
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
    allow_switch=True,
)


class E2EKey(OrgAPIKeyMixin, TimestampMixin):
    """The application's concrete organization key model."""

    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [SigningKey(secret="orgs-routes-e2e-secret-0123456789", version=1)]
        key_display_prefix = "sk_e2e_"

    id: int = Field(primary_key=True, auto=True)


# ── Application under test ───────────────────────────────────────────────────
# debug=False so the registered exception statuses (409/403) are what a client
# sees, rather than the framework's debug traceback page.
app = HyperApp(title="orgs-routes-e2e-fixture", database=DB_URL, debug=False)
auth = SessionAuth(secret="orgs-routes-e2e-session-secret-0123456789")
install_session_enrichment(POLICY)
register_org_requirements()

_registry = PlanRegistry()
_registry.register(Plan(name="team", seats=10, entitlements=frozenset()))

# get_db() is the process-wide pool the ORM defaults to and connects on first
# access, so the service and the meter engine bind to the very pool the request
# path uses — under the native server and under the in-process client alike.
_engine = MeterEngine(get_db())
_service = OrgService(
    get_db(),
    POLICY,
    registry=_registry,
    engine=_engine,
    api_key_model=E2EKey,
)

app.use(auth)
app.use(OrgAPIKeyAuth(model=E2EKey))
app.use(TenantMiddleware(resolve_tenant=make_org_resolver(POLICY)))


async def seed(db) -> None:
    """The rows ``hyper setup --seed`` creates: the role set, the meter and the
    two users. The organizations are the journey's to create.
    """
    engine = MeterEngine(db)
    await ensure_org_roles(db)
    await engine.define_meter(
        METER, [DimensionSpec("requests", "counter", "req", "sum")]
    )
    for username in [
        f"{base}_{path}" for base in (FOUNDER, JOINER) for path in DISPATCH_PATHS
    ]:
        await User.objects.using(db).create(
            username=username,
            email=f"{username}@example.test",
            password_hash="x",
        )


@app.get("/_ready")
async def ready(request):
    """Readiness probe."""
    return {"ok": True}


@app.post("/_login")
async def login(request):
    """Establish a session for the named user."""
    body = await request.json()
    db = get_db()
    user = await User.objects.using(db).filter(username=body["username"]).first()
    session = await build_session_data(user.id, db, id=user.id, username=user.username)
    response = Response.json(
        {"user_id": user.id, "active_org_id": session["active_org_id"]}
    )
    auth.login(response, session, request)
    return response


@app.post("/_record")
async def record_usage(request):
    """Record one metered event for a member, so the usage route has something."""
    body = await request.json()
    engine = MeterEngine(get_db())
    await engine.record(
        METER,
        member_account(int(body["user_id"]), int(body["org_id"])),
        {"requests": float(body["value"])},
    )
    return {"ok": True}


app.router.include("", orgs_router(_service, api_key_model=E2EKey, engine=_engine))


# ── The journey ──────────────────────────────────────────────────────────────


def run_journey(name: str, call) -> dict[str, object]:
    """Drive the whole product journey through one dispatch path.

    ``call(method, path, body_or_None, as_user)`` returns ``(status, body)``;
    ``as_user`` selects which client (founder or joiner) sends the request.
    Returns the statuses and key facts so the two paths can be compared.

    Every organization, invitation and key this creates is named after the
    path, so the second run starts from its own empty slate rather than from
    whatever the first one left — which is what a reset route used to have to
    undo, by deleting membership rows the write authority owns.
    """
    print(f"\n── {name} ──")
    trace: dict[str, object] = {}
    acme = f"e2ej-{name}-acme"
    globex = f"e2ej-{name}-globex"
    founder_name = f"{FOUNDER}_{name}"
    joiner_name = f"{JOINER}_{name}"
    invitee = f"{joiner_name}@example.test"

    status, body = call("GET", "/orgs/", None, "founder")
    trace["anonymous_list"] = status
    check(
        f"[{name}] an unauthenticated list is refused",
        status in (401, 403),
        str(status),
    )

    status, body = call("POST", "/_login", {"username": founder_name}, "founder")
    founder_id = body["user_id"]
    check(f"[{name}] the founder logs in", status == 200, str(status))

    status, body = call("POST", "/orgs/", {"slug": acme, "name": "E2E Acme"}, "founder")
    trace["create"] = status
    acme_id = body["id"] if status == 201 else None
    check(
        f"[{name}] the founder creates an organization",
        status == 201,
        f"{status} {body}",
    )

    status, body = call(
        "POST", "/orgs/", {"slug": globex, "name": "E2E Globex"}, "founder"
    )
    globex_id = body["id"] if status == 201 else None
    check(
        f"[{name}] a second organization is created", status == 201, f"{status} {body}"
    )

    call("POST", "/_login", {"username": founder_name}, "founder")

    status, body = call("GET", "/orgs/", None, "founder")
    trace["list"] = status
    check(
        f"[{name}] both memberships are listed",
        status == 200 and len(body["orgs"]) == 2,
        f"{status} {body}",
    )

    status, _ = call("GET", f"/orgs/{globex}", None, "founder")
    trace["mismatch"] = status
    check(
        f"[{name}] a slug that is not the active organization is 403",
        status == 403,
        str(status),
    )

    status, _ = call("GET", "/orgs/e2ej-nope", None, "founder")
    trace["unknown"] = status
    check(f"[{name}] an unknown slug is 404", status == 404, str(status))

    status, body = call(
        "POST",
        f"/orgs/{acme}/invites",
        {"email": invitee, "roles": ["member"]},
        "founder",
    )
    trace["invite"] = status
    token = field(body, "token", str) if status == 201 else None
    check(f"[{name}] the founder invites the joiner", status == 201, f"{status} {body}")

    call("POST", "/_login", {"username": joiner_name}, "joiner")
    status, body = call("POST", "/invites/accept", {"token": token}, "joiner")
    trace["accept"] = status
    check(
        f"[{name}] the joiner accepts and becomes a member",
        status == 201 and body["roles"] == ["member"],
        f"{status} {body}",
    )
    joiner_id = body["user_id"] if status == 201 else None

    status, _ = call("POST", "/invites/accept", {"token": token}, "joiner")
    trace["reuse"] = status
    check(f"[{name}] the invitation is single use", status == 410, str(status))

    status, body = call("POST", f"/orgs/{globex}/switch", {}, "founder")
    trace["switch"] = status
    check(
        f"[{name}] switching re-issues the session under the new organization",
        status == 200 and body["active_org_id"] == globex_id,
        f"{status} {body}",
    )
    status, body = call("GET", "/orgs/", None, "founder")
    check(
        f"[{name}] the re-issued cookie carries the switched organization",
        body["active_org_id"] == globex_id,
        str(body),
    )
    call("POST", f"/orgs/{acme}/switch", {}, "founder")

    status, body = call(
        "POST", f"/orgs/{acme}/keys", {"name": "ci", "scopes": "*"}, "founder"
    )
    trace["key"] = status
    raw_key = field(body, "key", str) if status == 201 else None
    check(
        f"[{name}] an API key is minted and the raw key returned once",
        status == 201 and bool(raw_key),
        f"{status} {body}",
    )
    status, body = call("GET", f"/orgs/{acme}/keys", None, "founder")
    check(
        f"[{name}] the listing never carries the raw key or its hash",
        status == 200
        and all("key" not in k and "key_hash" not in k for k in body["results"]),
        f"{status} {body}",
    )

    call(
        "POST",
        "/_record",
        {"user_id": founder_id, "org_id": acme_id, "value": 4},
        "founder",
    )
    call(
        "POST",
        "/_record",
        {"user_id": joiner_id, "org_id": acme_id, "value": 6},
        "founder",
    )

    status, body = call(
        "GET",
        f"/orgs/{acme}/usage?meter={METER}&dimension=requests&period=monthly",
        None,
        "founder",
    )
    trace["usage"] = status
    trace["usage_total"] = field(body, "total.sum", float) if status == 200 else None
    check(
        f"[{name}] usage rolls both members up to the organization",
        status == 200 and body["total"]["sum"] == 10.0,
        f"{status} {body}",
    )

    return trace


def native_caller(base: str):
    """A caller over real sockets, holding one cookie jar per user."""
    jars: dict[str, dict[str, str]] = {"founder": {}, "joiner": {}}

    def call(method: str, path: str, payload, as_user: str):
        jar = jars[as_user]
        headers = {}
        if jar:
            headers["cookie"] = "; ".join(f"{k}={v}" for k, v in jar.items())
        body = None
        if payload is not None:
            body = json.dumps(payload).encode()
            headers["content-type"] = "application/json"
        resp = _http_request(method, f"{base}{path}", body=body, headers=headers)
        jar.update(resp.cookies)
        # Every route on this app answers a JSON object, refusals included
        # (debug=False): a body that is not one fails here, naming the request.
        return resp.status, resp.object()

    return call


def asgi_caller():
    """The same journey through the in-process client."""
    clients = {"founder": TestClient(app), "joiner": TestClient(app)}

    def call(method: str, path: str, payload, as_user: str):
        resp = clients[as_user].request(method, path, json=payload)
        # The same contract in process: a body that is not JSON raises here.
        return resp.status, resp.json()

    return call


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


def main() -> bool:
    print("=" * 64)
    print("Organization routes, native and ASGI")
    print("=" * 64)
    hyper_setup(f"{SELF}:app", seed=f"{SELF}:seed", drop=True, env=_child_env())
    pythonpath = _child_env()["PYTHONPATH"]
    with AppRunner(
        "test_orgs_routes_e2e:app",
        port=PORT,
        readiness_path="/_ready",
        env={"PYTHONPATH": pythonpath, "DATABASE_URL": DB_URL},
    ) as r:
        native = run_journey("native", native_caller(f"http://{r.host}:{r.port}"))

    asgi = run_journey("asgi", asgi_caller())

    print("\n── parity ──")
    for key in sorted(native):
        check(
            f"native and ASGI agree on {key}",
            native[key] == asgi[key],
            f"native={native[key]!r} asgi={asgi[key]!r}",
        )

    return finish()


if __name__ == "__main__":
    run_main(main)
