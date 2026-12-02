#!/usr/bin/env python3
# hyper-test: e2e
"""``allow_switch=False`` with a ``path_prefix``, driven end to end.

The organization-first product shape reads the organization off the URL
(``/o/{slug}/...``) and pins each user to the one organization their session
established: ``OrgPolicy(path_prefix="/o/", allow_switch=False)``. Both halves
shipped and were unit-tested apart, and the combination was never served.

It could not work. With a prefix set, ``_explicit_claim`` returns the path
segment on EVERY request under the prefix, and the resolver refused any claim
at all when switching was disabled — so the caller's own organization, on the
caller's own URL, was refused like a stranger's. Every route under the prefix
answered 403 and the shape was unconfigurable rather than merely restrictive.

``allow_switch`` governs SWITCHING: selecting a membership other than the one
the session is acting in. A selection naming the active organization selects
nothing. This drives the distinction over the native server and in process:

- the caller's own organization, named in the URL, is served;
- a header naming that same organization is served too;
- another membership of the SAME caller, named in the URL or in a header, is
  refused, which is what disabling switching is for;
- a route outside the prefix still acts in the active organization;
- an anonymous request is refused wherever it is addressed.

Usage:
    uv run hyper-test orgs_no_switch_prefix_e2e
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
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)

PORT = TEST_PORTS["orgs_no_switch"]
DB_URL = isolated_database_url()

SELF = "test_orgs_no_switch_prefix_e2e"
MEMBER = "orgs_noswitch_member"
OWNER = "orgs_noswitch_owner"
HOME = "noswitch-home"
OTHER = "noswitch-other"

# The organization-first shape: the organization is a URL segment, and the
# session's active organization is the only one a request may act in.
POLICY = OrgPolicy(
    direct_add=True, require_org=True, allow_switch=False, path_prefix="/o/"
)

# ── Application under test ───────────────────────────────────────────────────
app = HyperApp(title="orgs-no-switch-fixture", database=DB_URL, debug=False)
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
    resp = Response.json(
        {
            "ok": True,
            "active_org_id": session["active_org_id"],
            "orgs": [entry["id"] for entry in session["orgs"]],
        }
    )
    auth.login(resp, session, request)
    return resp


@app.get("/o/{slug}/projects")
@guard(Require.org_member())
async def prefixed(request, slug: str):
    """A route whose organization comes out of its own URL."""
    return {"org_id": current_org().tenant_id, "slug_in_url": slug}


@app.get("/projects")
@guard(Require.org_member())
async def unprefixed(request):
    """A route outside the prefix: the session's active organization applies."""
    return {"org_id": current_org().tenant_id}


# ── Fixture ──────────────────────────────────────────────────────────────────


async def seed(db) -> None:
    """One member with two memberships: their own, and somebody else's."""
    set_db(db)
    await ensure_org_roles(db)
    engine = MeterEngine(db)
    await engine.ensure_tables()

    member = await User.objects.using(db).create(
        username=MEMBER, email=f"{MEMBER}@example.test", password_hash="x"
    )
    owner = await User.objects.using(db).create(
        username=OWNER, email=f"{OWNER}@example.test", password_hash="x"
    )

    service = OrgService(db, POLICY, engine=engine)
    # Created first, so it is the member's default and their active one.
    await service.create_org(member, HOME, "No-switch Home")
    other = await service.create_org(owner, OTHER, "No-switch Other")
    await service.add_member(owner, other, member)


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
class Session:
    """What login established for the caller."""

    active_org_id: int
    org_ids: tuple[int, ...]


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

    anonymous = path.record("anonymous", path.anon_get(f"/o/{HOME}/projects", {}))
    check(
        f"[{name}] an anonymous prefixed request is refused",
        anonymous.status in (401, 403),
        str(anonymous.status),
    )

    session = path.login()
    check(
        f"[{name}] the caller holds two memberships, one of them active",
        len(session.org_ids) == 2 and session.active_org_id in session.org_ids,
        f"active={session.active_org_id} orgs={session.org_ids}",
    )
    other_id = next(i for i in session.org_ids if i != session.active_org_id)

    own = path.record("own_prefix", path.authed_get(f"/o/{HOME}/projects", {}))
    check(
        f"[{name}] the caller's OWN organization on its own prefixed URL is served",
        own.status == 200 and own.body["org_id"] == session.active_org_id,
        f"{own.status} {own.body}",
    )

    own_header = path.record(
        "own_header", path.authed_get("/projects", {"x-org-id": HOME})
    )
    check(
        f"[{name}] a header naming the active organization is served too",
        own_header.status == 200 and own_header.body["org_id"] == session.active_org_id,
        f"{own_header.status} {own_header.body}",
    )

    switch_path = path.record(
        "other_prefix", path.authed_get(f"/o/{OTHER}/projects", {})
    )
    check(
        f"[{name}] another membership named in the URL is refused",
        switch_path.status == 403,
        f"{switch_path.status} {switch_path.body}",
    )

    switch_header = path.record(
        "other_header", path.authed_get("/projects", {"x-org-id": OTHER})
    )
    check(
        f"[{name}] another membership named in a header is refused",
        switch_header.status == 403,
        f"{switch_header.status} {switch_header.body}",
    )
    check(
        f"[{name}] and the refused membership is a real one, so this is a switch",
        other_id != session.active_org_id,
        str(other_id),
    )

    plain = path.record("unprefixed", path.authed_get("/projects", {}))
    check(
        f"[{name}] a route outside the prefix acts in the active organization",
        plain.status == 200 and plain.body["org_id"] == session.active_org_id,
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

    def login_fn() -> Session:
        resp = http_post(f"{base}/login", body={})
        cookies.update(resp.cookies)
        return Session(resp.json["active_org_id"], tuple(resp.json["orgs"]))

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

    def login_fn() -> Session:
        body = client.post("/login").json()
        return Session(body["active_org_id"], tuple(body["orgs"]))

    def authed_get(path: str, extra: dict[str, str]) -> Answer:
        return _answer(client.get(path, headers=extra))

    def anon_get(path: str, extra: dict[str, str]) -> Answer:
        return _answer(anon.get(path, headers=extra))

    return Dispatch("asgi", login_fn, authed_get, anon_get)


def main() -> bool:
    print("=" * 64)
    print("Organization-first routing with switching disabled")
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
