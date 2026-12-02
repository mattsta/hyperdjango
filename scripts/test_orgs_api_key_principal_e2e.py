#!/usr/bin/env python3
# hyper-test: e2e
"""One API-key request gets ONE answer, on both dispatch paths.

What was wrong: an organization API key was verified once and then re-read by
everything downstream, each in its own way. The guard's organization
requirements read the principal the key middleware attached and admitted the
caller. ``request.user`` was left exactly as ``SessionAuth`` left it — an
``AnonymousUser`` — so ``Require.authenticated()`` denied the same request, the
REST ``IsAuthenticated`` permission class denied it, and
``APIKeyAuthentication`` "succeeded" by handing back that anonymous user, which
the very next permission class refused. One accepted credential, four
authorities, four answers.

Why it mattered: whether a key-authenticated caller was admitted depended on
which gate style the route's author happened to choose, and a request admitted
by the guard could still be attributed to nobody — billable usage silently
dropped, and a rate-limit bucket shared with every anonymous visitor.

What this proves, driven over real HTTP through the native Zig server AND
through the in-process ASGI client, because the whole value of one principal is
that it is one principal whichever path served the request:

- for a valid key, every reader agrees: the guard's organization requirements,
  ``Require.authenticated()`` and ``Require.api_key()``, the REST
  authentication and permission classes, the metering account resolver, the
  rate-limit organization key, and the tenant context all name the SAME
  organization and the same roles, and all treat the caller as authenticated;
- the identity is the principal object itself, not a shape reconstructed from
  the header by each reader;
- authority stops where the key's does: the same principal is refused by
  ``Require.staff()``, because an organization role is not a platform group;
- for a forged, revoked or expired key every reader refuses with the SAME
  status, because the refusal happens once, before any of them run;
- ``hyperdjango_org_api_key_auth_total`` moves exactly once per request, with
  the label that names what happened;
- a session request with no key is unaffected — the principal is not invented
  for callers who did not present one.

Reverting the principal assignment in ``OrgAPIKeyAuth.__call__`` leaves the
identity readers answering "anonymous" while the organization readers answer
"Acme", and the agreement checks here fail.

Usage:
    uv run hyper-test orgs_api_key_principal_e2e
"""

import asyncio
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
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
    ensure_org_roles,
    install_session_enrichment,
    make_org_resolver,
    register_org_requirements,
)
from hyperdjango.orgs.metering import parse_account, resolve_account  # noqa: E402
from hyperdjango.ratelimit import org_key, user_key  # noqa: E402
from hyperdjango.response import Response  # noqa: E402
from hyperdjango.rest import APIKeyAuthentication, IsAuthenticated  # noqa: E402
from hyperdjango.signing import SigningKey  # noqa: E402
from hyperdjango.telemetry import disable, enable  # noqa: E402
from hyperdjango.telemetry.metrics import collect_prometheus_text  # noqa: E402
from hyperdjango.tenancy import TenantMiddleware  # noqa: E402
from hyperdjango.testing import TestClient  # noqa: E402
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)  # noqa: E402

PORT = TEST_PORTS["orgs_key_principal"]
# env-boundary: suite-local database locator, the same one every e2e file
# resolves, not a framework configuration read.
DB_URL = isolated_database_url()

SELF = "test_orgs_api_key_principal_e2e"
MEMBER = "keyprincipal_member"
ACME = "keyprincipal-acme"
KEY_TABLE = "orgs_key_principal_e2e_keys"
FORGED_KEY = "sk_princ_" + "A" * 48

POLICY = OrgPolicy(require_org=True, allow_switch=True)
PLANS = PlanRegistry()
PLANS.register(Plan(name="free", seats=5, entitlements=frozenset()), default=True)


class PrincipalKey(OrgAPIKeyMixin, TimestampMixin):
    """The application's concrete organization key model."""

    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [SigningKey(secret="orgs-key-principal-e2e-secret-0123456", version=1)]
        key_display_prefix = "sk_princ_"

    id: int = Field(primary_key=True, auto=True)


# ── Application under test ───────────────────────────────────────────────────
app = HyperApp(title="orgs-key-principal-fixture", database=DB_URL, debug=False)
auth = SessionAuth(secret=get_setting("SESSION_SECRET"))
install_session_enrichment(POLICY)
register_org_requirements()
app.use(auth)
app.use(OrgAPIKeyAuth(model=PrincipalKey))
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


@app.get("/readers")
async def readers(request):
    """Every non-guard reader of "who is this caller", answering at once.

    Each one is called exactly as the framework calls it, so what comes back is
    what a real rate limiter, meter and REST view would see.
    """
    principal = request.api_principal
    user = request.user
    org = current_org()

    account = resolve_account(request)
    account_ref = None
    if account is not None:
        ref = parse_account(account)
        account_ref = {"kind": ref.kind, "org_id": ref.org_id, "user_id": ref.user_id}

    authenticator = APIKeyAuthentication()
    result = await authenticator.authenticate(request)
    rest_user = None if result is None else result.user

    return {
        "principal": None
        if principal is None
        else {
            "org_id": principal.org_id,
            "user_id": principal.user_id,
            "roles": sorted(principal.org_roles),
            "via": principal.via,
        },
        "identity": {
            "type": type(user).__name__,
            "authenticated": user is not None and user.is_authenticated,
            "id": None if user is None else user.id,
            "org_id": None if user is None else user.org_id,
            "roles": [] if user is None else sorted(user.org_roles),
            "is_staff": None if user is None else user.is_staff,
            "is_principal": user is principal,
        },
        "metering": account_ref,
        "ratelimit": {"org": org_key(request), "user": user_key(request)},
        "tenant_org_id": None if org is None else org.tenant_id,
        "rest": {
            "is_authenticated": await IsAuthenticated().has_permission(request, None),
            "declined": authenticator.declined,
            "auth_user_is_principal": rest_user is principal,
            "auth_org_id": None if rest_user is None else rest_user.org_id,
            "auth_roles": [] if rest_user is None else sorted(rest_user.org_roles),
        },
        "api_key_valid": request.api_key_valid,
    }


@app.get("/guard/member")
@guard(Require.org_member())
async def guard_member(request):
    return {"org_id": current_org().tenant_id, "roles": sorted(request.user.org_roles)}


@app.get("/guard/role")
@guard(Require.org_role("owner"))
async def guard_role(request):
    return {"org_id": current_org().tenant_id}


@app.get("/guard/authed")
@guard(Require.authenticated())
async def guard_authed(request):
    return {"id": request.user.id, "org_id": request.user.org_id}


@app.get("/guard/apikey")
@guard(Require.api_key())
async def guard_apikey(request):
    return {"org_id": request.api_principal.org_id}


@app.get("/guard/staff")
@guard(Require.staff())
async def guard_staff(request):
    return {"staff": True}


# ── Fixture ──────────────────────────────────────────────────────────────────


async def seed(db) -> None:
    """One member who owns one organization, written through OrgService."""
    set_db(db)
    await ensure_org_roles(db)
    engine = MeterEngine(db)
    await engine.ensure_tables()

    member = await User.objects.using(db).create(
        username=MEMBER, email=f"{MEMBER}@example.test", password_hash="x"
    )
    service = OrgService(db, POLICY, registry=PLANS, engine=engine)
    await service.create_org(member, ACME, "Key Principal Acme")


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


@dataclass(slots=True)
class Keys:
    """The four credentials the tour presents."""

    valid: str
    revoked: str
    expired: str
    org_id: int
    user_id: int


async def mint_keys() -> tuple[Database, Keys]:
    """Open one working key and two that must be refused."""
    db = Database(DB_URL, max_size=3)
    await db.connect()
    set_db(db)
    member = await User.objects.using(db).filter(username=MEMBER).first()
    acme = await Organization.objects.using(db).filter(slug=ACME).first()

    good = await PrincipalKey.generate(
        org_id=acme.id, created_by_user_id=member.id, name="tour", scopes="read"
    )
    dead = await PrincipalKey.generate(
        org_id=acme.id, created_by_user_id=member.id, name="revoked", scopes="read"
    )
    await PrincipalKey.deactivate(dead.instance.id, db=db)
    stale = await PrincipalKey.generate(
        org_id=acme.id,
        created_by_user_id=member.id,
        name="expired",
        scopes="read",
        expires_at=datetime.now(UTC) - timedelta(days=1),
    )
    return db, Keys(
        valid=good.raw_key,
        revoked=dead.raw_key,
        expired=stale.raw_key,
        org_id=acme.id,
        user_id=member.id,
    )


# ── One tour, two dispatch paths ─────────────────────────────────────────────


@dataclass(slots=True)
class Answer:
    """One request's outcome, reduced to what the tour compares."""

    status: int
    body: dict[str, object] | None = None


@dataclass(slots=True)
class Dispatch:
    """A dispatch path, as the two calls the tour needs of it."""

    name: str
    login: object
    get: object
    answers: dict[str, Answer] = field(default_factory=dict)

    def record(self, key: str, answer: Answer) -> Answer:
        self.answers[key] = answer
        return answer


def _key_headers(raw: str) -> dict[str, str]:
    """How a machine client presents a key.

    ``X-API-Key`` because both the organization middleware's alternate header
    and the REST authenticator's header name it — the same request reaches both
    readers, which is the point.
    """
    return {"x-api-key": raw}


def run_tour(path: Dispatch, keys: Keys) -> None:
    """Drive every reader through one dispatch path."""
    print(f"\n── {path.name} ──")
    name = path.name
    valid = _key_headers(keys.valid)

    # ── The four readers, one valid key ─────────────────────────────────────
    seen = path.record("readers", path.get("/readers", valid))
    check(f"[{name}] a key request reaches the handler", seen.status == 200, str(seen))
    if seen.status != 200:
        return
    body = seen.body

    principal = body["principal"]
    check(
        f"[{name}] the key produced a principal for its organization",
        principal is not None
        and principal["org_id"] == keys.org_id
        and principal["via"] == "api_key",
        json.dumps(principal),
    )
    roles = principal["roles"]
    check(
        f"[{name}] the principal carries the creator's roles",
        "owner" in roles,
        str(roles),
    )

    identity = body["identity"]
    check(
        f"[{name}] the request's identity IS that principal object",
        identity["is_principal"] and identity["type"] == "OrgPrincipal",
        json.dumps(identity),
    )
    check(
        f"[{name}] the identity reader calls the caller authenticated",
        identity["authenticated"],
        json.dumps(identity),
    )
    check(
        f"[{name}] the identity reader names the same organization and roles",
        identity["org_id"] == keys.org_id and identity["roles"] == roles,
        json.dumps(identity),
    )
    check(
        f"[{name}] the identity grants no platform staff",
        identity["is_staff"] is False,
        json.dumps(identity),
    )

    rest = body["rest"]
    check(
        f"[{name}] REST authentication hands back the same principal",
        rest["auth_user_is_principal"],
        json.dumps(rest),
    )
    check(
        f"[{name}] REST authentication did not decline the key it accepted",
        rest["declined"] is False,
        json.dumps(rest),
    )
    check(
        f"[{name}] the REST permission class admits the caller the guard admits",
        rest["is_authenticated"],
        json.dumps(rest),
    )
    check(
        f"[{name}] REST names the same organization and roles",
        rest["auth_org_id"] == keys.org_id and rest["auth_roles"] == roles,
        json.dumps(rest),
    )

    metering = body["metering"]
    check(
        f"[{name}] metering attributes the request to the key's organization",
        metering is not None
        and metering["org_id"] == keys.org_id
        and metering["user_id"] == keys.user_id,
        json.dumps(metering),
    )

    limits = body["ratelimit"]
    # account-id-format: these are rate-limit bucket keys, not metering account
    # ids — the assertion is about which caller the limiter counts against, and
    # the wire format is the thing being pinned.
    check(
        f"[{name}] the rate-limit organization key names that organization",
        limits["org"] == f"org:{keys.org_id}",
        json.dumps(limits),
    )
    check(
        f"[{name}] the rate-limit user key is the caller, not a shared anonymous one",
        limits["user"] == f"user:{keys.user_id}",
        json.dumps(limits),
    )

    check(
        f"[{name}] the tenant context is that organization",
        body["tenant_org_id"] == keys.org_id,
        str(body["tenant_org_id"]),
    )
    check(
        f"[{name}] 'a valid key is present' agrees with 'a principal is present'",
        body["api_key_valid"] is True,
        str(body["api_key_valid"]),
    )

    # ── The guard readers, same key ─────────────────────────────────────────
    member = path.record("guard_member", path.get("/guard/member", valid))
    check(
        f"[{name}] the guard's org_member admits the key and names the org",
        member.status == 200 and member.body["org_id"] == keys.org_id,
        str(member),
    )
    check(
        f"[{name}] the guard reads the same roles the other readers read",
        member.status == 200 and member.body["roles"] == roles,
        str(member.body),
    )

    role = path.record("guard_role", path.get("/guard/role", valid))
    check(
        f"[{name}] the guard's org_role admits the owner key",
        role.status == 200,
        str(role),
    )

    authed = path.record("guard_authed", path.get("/guard/authed", valid))
    check(
        f"[{name}] Require.authenticated() admits the key it used to refuse",
        authed.status == 200 and authed.body["org_id"] == keys.org_id,
        str(authed),
    )

    apikey = path.record("guard_apikey", path.get("/guard/apikey", valid))
    check(
        f"[{name}] Require.api_key() admits the key the middleware accepted",
        apikey.status == 200,
        str(apikey),
    )

    staff = path.record("guard_staff", path.get("/guard/staff", valid))
    check(
        f"[{name}] an organization role is not platform staff",
        staff.status == 403,
        str(staff),
    )

    # ── Refusals: one decision, reached before any reader ────────────────────
    for label, raw in (
        ("forged", FORGED_KEY),
        ("revoked", keys.revoked),
        ("expired", keys.expired),
    ):
        headers = _key_headers(raw)
        statuses = {}
        for route in ("/readers", "/guard/member", "/guard/authed", "/guard/apikey"):
            answer = path.record(f"{label}:{route}", path.get(route, headers))
            statuses[route] = answer.status
        check(
            f"[{name}] a {label} key is refused 401 by every reader alike",
            set(statuses.values()) == {401},
            json.dumps(statuses),
        )

    # ── A session request is untouched by any of this ────────────────────────
    org_id = path.login()
    session_seen = path.record("session_readers", path.get("/readers", {}))
    check(
        f"[{name}] a session request has no API-key principal",
        session_seen.status == 200 and session_seen.body["principal"] is None,
        str(session_seen.status),
    )
    session_identity = session_seen.body["identity"]
    check(
        f"[{name}] a session request keeps its session identity",
        session_identity["type"] == "SessionUser"
        and session_identity["id"] is not None,
        json.dumps(session_identity),
    )
    check(
        f"[{name}] a session request still resolves its organization",
        session_seen.body["tenant_org_id"] == org_id,
        str(session_seen.body["tenant_org_id"]),
    )
    check(
        f"[{name}] no key was invented for a caller who presented none",
        session_seen.body["api_key_valid"] is False,
        str(session_seen.body["api_key_valid"]),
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

    def get(path: str, extra: dict[str, str]) -> Answer:
        headers = dict(extra)
        if cookies:
            headers["cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
        return _answer(f"{base}{path}", headers)

    return Dispatch("native", login_fn, get)


def asgi_path() -> Dispatch:
    client = TestClient(app)

    def _answer(resp) -> Answer:
        try:
            return Answer(resp.status, resp.json())
        except ValueError:
            return Answer(resp.status, None)

    def login_fn() -> int:
        return client.post("/login").json()["active_org_id"]

    def get(path: str, extra: dict[str, str]) -> Answer:
        return _answer(client.get(path, headers=extra))

    return Dispatch("asgi", login_fn, get)


def _series(text: str, result: str) -> float:
    """The org API-key auth counter for one result label, 0.0 if unseen."""
    name = "hyperdjango_org_api_key_auth_total"
    for line in text.splitlines():
        if not line.startswith(name + "{"):
            continue
        head, _, value = line.rpartition(" ")
        if f'result="{result}"' in head:
            return float(value)
    return 0.0


def metric_moves_once(keys: Keys) -> None:
    """Every key request bumps the counter once, with the right label.

    In-process, because the counter lives in the process that served the
    request; the native path proves the decision, this proves the record of it.
    """
    client = TestClient(app)
    enable()
    try:
        before = collect_prometheus_text().decode("utf-8")
        ok_before = _series(before, "ok")
        forged_before = _series(before, "forged")

        client.get("/readers", headers=_key_headers(keys.valid))
        after_one = collect_prometheus_text().decode("utf-8")
        check(
            "one accepted key request bumps result=ok exactly once",
            _series(after_one, "ok") - ok_before == 1.0,
            f"{ok_before} -> {_series(after_one, 'ok')}",
        )

        client.get("/readers", headers=_key_headers(FORGED_KEY))
        after_two = collect_prometheus_text().decode("utf-8")
        check(
            "one forged key request bumps result=forged exactly once",
            _series(after_two, "forged") - forged_before == 1.0,
            f"{forged_before} -> {_series(after_two, 'forged')}",
        )
        check(
            "a refused request does not also count as accepted",
            _series(after_two, "ok") - ok_before == 1.0,
            f"ok={_series(after_two, 'ok')}",
        )
    finally:
        disable()


def main() -> bool:
    print("=" * 64)
    print("One API-key request, one answer — native and ASGI")
    print("=" * 64)
    provision()
    db, keys = asyncio.run(mint_keys())
    try:
        env = _child_env()
        with AppRunner(
            f"{SELF}:app",
            port=PORT,
            readiness_path="/_ready",
            env={"PYTHONPATH": env["PYTHONPATH"], "DATABASE_URL": DB_URL},
        ) as runner:
            native = native_path(f"http://{runner.host}:{runner.port}")
            run_tour(native, keys)

        asgi = asgi_path()
        run_tour(asgi, keys)
        metric_moves_once(keys)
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
