#!/usr/bin/env python3
# hyper-test: e2e
"""The ``/o/{slug}/...`` routing shape, driven end to end on both paths.

``OrgPolicy.path_prefix`` is the GitHub-shaped URL form the design names as the
multi-membership product's routing model: the organization a request acts in is
read off the URL rather than out of a header or the session. It shipped
implemented and unit-tested, and nothing ever ran it — no service set it, no
route was mounted under one, and no request was ever served through one. A
routing shape with no end-to-end evidence is a promise, not a feature.

This boots an application whose whole product surface lives under the prefix
and drives it over the native server and in process, asserting:

- the organization comes from the URL, with no header and no switch;
- the SAME session under a different prefixed URL acts in the other
  organization, which is what the shape is for;
- a prefixed URL naming an organization the caller does not belong to is
  refused rather than quietly served as their own;
- a header claim wins over the path, so a client that has switched is not
  silently held in the organization baked into its links;
- a route outside the prefix still acts in the session's active organization,
  so adding the prefix does not require moving every route under it;
- an anonymous request is refused wherever it is addressed.

Usage:
    uv run hyper-test orgs_path_prefix_e2e
"""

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
from hyperdjango.database import get_db, set_db  # noqa: E402
from hyperdjango.guard import Require, guard  # noqa: E402
from hyperdjango.metering import MeterEngine  # noqa: E402
from hyperdjango.orgs import (  # noqa: E402
    OrgPolicy,
    OrgService,
    current_org,
    ensure_org_roles,
    install_session_enrichment,
    make_org_resolver,
    register_org_requirements,
)
from hyperdjango.response import Response  # noqa: E402
from hyperdjango.tenancy import TenantMiddleware  # noqa: E402
from hyperdjango.testing import TestClient  # noqa: E402
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)  # noqa: E402

PORT = TEST_PORTS["orgs_path_prefix"]
# env-boundary: suite-local database locator, the same one every e2e file
# resolves, not a framework configuration read.
DB_URL = isolated_database_url()

SELF = "test_orgs_path_prefix_e2e"
MEMBER = "orgs_prefix_member"
OTHER = "orgs_prefix_other"
ACME = "prefix-acme"
GLOBEX = "prefix-globex"
INITECH = "prefix-initech"

# The product shape: the organization is a URL segment under /o/.
POLICY = OrgPolicy(
    direct_add=True, require_org=True, allow_switch=True, path_prefix="/o/"
)

# ── Application under test ───────────────────────────────────────────────────
app = HyperApp(title="orgs-path-prefix-fixture", database=DB_URL, debug=False)
auth = SessionAuth(secret=get_setting("SESSION_SECRET"))
install_session_enrichment(POLICY)
register_org_requirements()
app.use(auth)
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


@app.get("/o/{slug}/projects")
@guard(Require.org_member())
async def prefixed(request, slug: str):
    """A route whose organization comes out of its own URL."""
    org = current_org()
    return {"org_id": org.tenant_id, "slug_in_url": slug}


@app.get("/projects")
@guard(Require.org_member())
async def unprefixed(request):
    """A route outside the prefix: the session's active organization applies."""
    return {"org_id": current_org().tenant_id}


# ── Fixture ──────────────────────────────────────────────────────────────────


async def seed(db) -> None:
    """Two organizations the member belongs to, and one they do not."""
    set_db(db)
    await ensure_org_roles(db)
    engine = MeterEngine(db)
    await engine.ensure_tables()

    member = await User.objects.using(db).create(
        username=MEMBER, email=f"{MEMBER}@example.test", password_hash="x"
    )
    other = await User.objects.using(db).create(
        username=OTHER, email=f"{OTHER}@example.test", password_hash="x"
    )

    service = OrgService(db, POLICY, engine=engine)
    # Acme is created first, so it is the member's default and the one an
    # unprefixed request acts in.
    await service.create_org(member, ACME, "Prefix Acme")
    globex = await service.create_org(other, GLOBEX, "Prefix Globex")
    await service.add_member(other, globex, member)
    await service.create_org(other, INITECH, "Prefix Initech")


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


def run_tour(path: Dispatch) -> None:
    name = path.name
    print(f"\n── {name} ──")

    anonymous = path.record("anonymous", path.anon_get(f"/o/{ACME}/projects", {}))
    check(
        f"[{name}] an anonymous prefixed request is refused",
        anonymous.status in (401, 403),
        str(anonymous.status),
    )

    acme_id = path.login()
    check(f"[{name}] login materializes an active organization", acme_id is not None)

    own = path.record("own_prefix", path.authed_get(f"/o/{ACME}/projects", {}))
    check(
        f"[{name}] the organization is read off the URL",
        own.status == 200 and own.body["org_id"] == acme_id,
        f"{own.status} {own.body}",
    )
    check(
        f"[{name}] and the route still sees its own path parameter",
        own.status == 200 and own.body["slug_in_url"] == ACME,
        str(own.body),
    )

    other = path.record("other_prefix", path.authed_get(f"/o/{GLOBEX}/projects", {}))
    globex_id = other.body["org_id"] if other.status == 200 else None
    check(
        f"[{name}] the same session under another prefix acts in that organization",
        other.status == 200 and globex_id not in (None, acme_id),
        f"{other.status} {other.body}",
    )

    stranger = path.record(
        "nonmember_prefix", path.authed_get(f"/o/{INITECH}/projects", {})
    )
    check(
        f"[{name}] a prefixed URL naming a non-membership is refused",
        stranger.status == 403,
        str(stranger.status),
    )

    header_wins = path.record(
        "header_over_path",
        path.authed_get(f"/o/{ACME}/projects", {"x-org-id": GLOBEX}),
    )
    check(
        f"[{name}] a header claim wins over the path",
        header_wins.status == 200 and header_wins.body["org_id"] == globex_id,
        f"{header_wins.status} {header_wins.body}",
    )

    plain = path.record("unprefixed", path.authed_get("/projects", {}))
    check(
        f"[{name}] a route outside the prefix acts in the active organization",
        plain.status == 200 and plain.body["org_id"] == acme_id,
        f"{plain.status} {plain.body}",
    )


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
    print("Organization routing by path prefix, native and ASGI")
    print("=" * 64)
    hyper_setup(f"{SELF}:app", seed=f"{SELF}:seed", drop=True, env=_child_env())
    env = _child_env()
    with AppRunner(
        f"{SELF}:app",
        port=PORT,
        readiness_path="/_ready",
        env={"PYTHONPATH": env["PYTHONPATH"], "DATABASE_URL": DB_URL},
    ) as runner:
        native = native_path(f"http://{runner.host}:{runner.port}")
        run_tour(native)

    asgi = asgi_path()
    run_tour(asgi)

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
