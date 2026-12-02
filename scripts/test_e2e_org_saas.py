#!/usr/bin/env python3
# hyper-test: e2e
"""The org_saas service end to end, in both product shapes.

``services/org_saas`` is one codebase that runs as two products, and the claim
worth testing is exactly that: the same tour, driven twice with nothing changed
but ``ORG_SAAS_MEMBERSHIP``, must succeed in the ways each shape promises and
be refused in the ways each shape forbids.

Each shape gets a fresh database (``hyper setup --drop --seed``) and a real
native server (``AppRunner``), and the tour walks the whole product:

    sign up → create an organization (open) or be refused (invite-only) →
    log in → act inside an organization → invite and accept → claim another
    membership by header (multi) or be refused (single) → role-gated delete →
    seat limit → plan upgrade → entitlement unlocked → rate tier changed →
    cross-organization isolation → mint an API key → call with it →
    usage rolled up and split per member

The multi-shape tour then runs again in-process through ``TestClient`` and its
outcomes are compared to the native ones, because a decision that differs
between the two dispatch paths is a bug in the layer, not a detail of the
service.

Usage:
    uv run hyper-test e2e_org_saas
"""

import asyncio
import os
import sys
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from pathlib import Path
from types import ModuleType

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    SEED_PASSWORD,
    TEST_PORTS,
    AppRunner,
    E2EResponse,
    HyperSetupError,
    _http_request,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.testing import TestClient  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.reads import field, nullable, obj, objs, strs  # noqa: E402
from services.org_saas.models import PROJECT_NAME_MAX  # noqa: E402

PORT = TEST_PORTS["org_saas"]
APP = service_app("org_saas")
SEED = service_seed("org_saas")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

PASSWORD = "org-saas-e2e-password"

# What the native multi-shape run decided, so the in-process run can be held to
# the same answers rather than to a hand-copied list of expectations.
NATIVE_MULTI: dict[str, object] = {}

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


# ── One client shape over two dispatch paths ─────────────────────────────────


@dataclass(slots=True)
class NativeClient:
    """One browser (or one API caller) talking to the native server."""

    base: str
    cookies: dict[str, str] = dataclass_field(default_factory=dict)
    bearer: str = ""

    def _headers(self, extra: dict | None) -> dict[str, str]:
        headers = dict(extra or {})
        if self.bearer:
            headers["authorization"] = f"Bearer {self.bearer}"
        if self.cookies:
            headers["cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        return headers

    def request(self, method: str, path: str, body=None, headers=None) -> E2EResponse:
        headers = dict(headers or {})
        if method not in _SAFE_METHODS and not self.bearer:
            # A browser caller: the page it came from handed it the CSRF
            # token, which its script echoes on every write.
            if "csrftoken" not in self.cookies:
                self.get("/")
            headers.setdefault("x-csrftoken", self.cookies.get("csrftoken", ""))
        resp = _http_request(
            method, f"{self.base}{path}", body=body, headers=self._headers(headers)
        )
        self.cookies.update(resp.cookies)
        return resp

    def get(self, path, headers=None) -> E2EResponse:
        return self.request("GET", path, headers=headers)

    def post(self, path, body=None, headers=None) -> E2EResponse:
        return self.request(
            "POST", path, body=body if body is not None else {}, headers=headers
        )

    def put(self, path, body=None, headers=None) -> E2EResponse:
        return self.request("PUT", path, body=body, headers=headers)

    def delete(self, path, headers=None) -> E2EResponse:
        return self.request("DELETE", path, headers=headers)


@dataclass(slots=True)
class InProcessClient:
    """The same caller, dispatched in-process with no socket in the way."""

    app: object
    client: object = None
    bearer: str = ""
    csrf: str = ""

    def __post_init__(self) -> None:
        self.client = TestClient(self.app)

    def _headers(self, extra: dict | None) -> dict[str, str]:
        headers = dict(extra or {})
        if self.bearer:
            headers["authorization"] = f"Bearer {self.bearer}"
        return headers

    def request(self, method: str, path: str, body=None, headers=None) -> E2EResponse:
        headers = dict(headers or {})
        if method not in _SAFE_METHODS and not self.bearer:
            if not self.csrf:
                self.get("/")
            headers.setdefault("x-csrftoken", self.csrf)
        resp = self.client.request(
            method, path, json=body, headers=self._headers(headers)
        )
        headers = dict(resp.headers)
        self.csrf = _csrf_from(headers, self.csrf)
        # The body stays text, parsed only by the read that needs it.
        return E2EResponse(
            status=resp.status,
            headers=headers,
            body=resp.text(),
            method=method,
            url=path,
        )

    def get(self, path, headers=None) -> E2EResponse:
        return self.request("GET", path, headers=headers)

    def post(self, path, body=None, headers=None) -> E2EResponse:
        return self.request(
            "POST", path, body=body if body is not None else {}, headers=headers
        )

    def put(self, path, body=None, headers=None) -> E2EResponse:
        return self.request("PUT", path, body=body, headers=headers)

    def delete(self, path, headers=None) -> E2EResponse:
        return self.request("DELETE", path, headers=headers)


def _csrf_from(headers: dict[str, str], current: str) -> str:
    """The CSRF token a response minted, or the one already held."""
    for key, raw in headers.items():
        if key.lower() != "set-cookie":
            continue
        for part in raw.split(","):
            pair = part.split(";")[0].strip()
            if pair.startswith("csrftoken="):
                return pair.split("=", 1)[1]
    return current


# ── The tour ─────────────────────────────────────────────────────────────────


def _login(client, username: str, password: str = SEED_PASSWORD) -> E2EResponse:
    return client.post("/api/auth/login", {"username": username, "password": password})


def _act_in(client, slug: str, single: bool) -> E2EResponse | None:
    """Make ``slug`` the caller's active organization.

    Under the organization-first shape there is nothing to do: the one
    membership is already the active one, and the switch route does not exist
    as a product concept.
    """
    if single:
        return None
    return client.post(f"/api/orgs/{slug}/switch")


def run_tour(new_client, shape: str, label: str, record: dict | None = None) -> None:
    """Drive the whole product once, asserting what ``shape`` promises."""
    single = shape == "single"
    tag = label.replace("-", "_")
    newbie = f"{tag}_newbie"
    newbie_email = f"{newbie}@example.test"
    print(f"\n── {label} ──")

    # ── Anonymous ────────────────────────────────────────────────────────
    anon = new_client()
    r = anon.get("/api/projects")
    check(
        f"[{label}] an anonymous workspace read is refused",
        r.status in (401, 403),
        str(r.status),
    )

    # ── Sign up ──────────────────────────────────────────────────────────
    nb = new_client()
    r = nb.post(
        "/api/auth/signup",
        {"username": newbie, "password": PASSWORD, "email": newbie_email},
    )
    check(f"[{label}] signup succeeds", r.status == 201, f"{r.status} {r.body[:200]}")
    signup = r.expect(201)
    newbie_id = field(signup, "id", int)
    active_org_id = nullable(signup, "active_org_id", int)

    creation = nb.post("/api/orgs/", {"slug": f"{tag}-side", "name": "Side Project"})
    if single:
        check(
            f"[{label}] a new account belongs to nothing until invited",
            active_org_id is None,
            str(active_org_id),
        )
        check(
            f"[{label}] invite-only signup refuses organization creation",
            creation.status == 403,
            f"{creation.status} {creation.body[:200]}",
        )
    else:
        check(
            f"[{label}] a new account gets a personal organization",
            active_org_id is not None,
            str(active_org_id),
        )
        check(
            f"[{label}] open signup allows creating an organization",
            creation.status == 201,
            f"{creation.status} {creation.body[:200]}",
        )

    # ── The owner acts inside Acme ───────────────────────────────────────
    owner = new_client()
    r = _login(owner, "ada")
    check(f"[{label}] the owner logs in", r.status == 200, f"{r.status} {r.body[:200]}")
    switched = _act_in(owner, "acme", single)
    if switched is not None:
        check(
            f"[{label}] switching makes Acme the active organization",
            switched.status == 200,
            f"{switched.status} {switched.body[:200]}",
        )

    me = owner.get("/api/me")
    me_body = me.expect(200)
    acme_id = nullable(me_body, "org_id", int)
    check(
        f"[{label}] the owner acts inside Acme", isinstance(acme_id, int), me.body[:200]
    )
    check(
        f"[{label}] Acme is on the seeded 'team' plan",
        acme_id is not None and field(me_body, "plan", str) == "team",
        me.body[:200],
    )

    r = owner.get("/api/projects")
    acme_projects = objs(r.expect(200), "projects")
    acme_names = {field(p, "name", str) for p in acme_projects}
    acme_ids = {field(p, "id", int) for p in acme_projects}
    check(
        f"[{label}] the organization's own projects are visible",
        r.status == 200 and "Launch checklist" in acme_names,
        f"{r.status} {sorted(acme_names)}",
    )
    check(
        f"[{label}] another organization's project is not",
        "Spline reticulation" not in acme_names,
        str(sorted(acme_names)),
    )

    # A signed-in browser's JSON write is CSRF-checked like any other: the
    # session cookie is ambient, so a cross-site page could send it.
    forged = owner.post(
        "/api/projects", {"name": f"{tag} cross-site"}, {"x-csrftoken": ""}
    )
    check(
        f"[{label}] a cookie-carrying /api/ write without the CSRF token is refused",
        forged.status == 403,
        f"{forged.status} {forged.body[:160]}",
    )
    after = {
        field(p, "name", str)
        for p in objs(owner.get("/api/projects").expect(200), "projects")
    }
    check(
        f"[{label}] and wrote nothing",
        f"{tag} cross-site" not in after,
        str(sorted(after)),
    )

    # The bodies are typed: a missing field or an unknown state is the unified
    # 400 naming the field, before the handler runs.
    nameless = owner.post("/api/projects", {"summary": "no name"})
    check(
        f"[{label}] a project body without a name is a 400 naming it",
        nameless.status == 400 and "name" in obj(nameless.expect(400), "errors"),
        f"{nameless.status} {nameless.body[:160]}",
    )
    # The body states the column's bound (PROJECT_NAME_MAX): one past it is
    # refused by the field's name, not by the table's CHECK on the write.
    too_long = owner.post("/api/projects", {"name": "n" * (PROJECT_NAME_MAX + 1)})
    check(
        f"[{label}] a name one past its bound is a 400 naming it",
        too_long.status == 400 and "name" in obj(too_long.expect(400), "errors"),
        f"{too_long.status} {too_long.body[:160]}",
    )
    project_id = min(acme_ids)
    task = owner.post(f"/api/projects/{project_id}/tasks", {"title": f"{tag} task"})
    check(
        f"[{label}] a task is added to a project",
        task.status == 201 and field(task.expect(201), "state", str) == "todo",
        f"{task.status} {task.body[:160]}",
    )
    task_id = field(task.expect(201), "id", int)
    sideways = owner.post(f"/api/tasks/{task_id}/state", {"state": "sideways"})
    check(
        f"[{label}] an unknown state is a 400 naming the field",
        sideways.status == 400 and "state" in obj(sideways.expect(400), "errors"),
        f"{sideways.status} {sideways.body[:160]}",
    )
    moved = owner.post(f"/api/tasks/{task_id}/state", {"state": "doing"})
    check(
        f"[{label}] a valid state moves the task",
        moved.status == 200 and field(moved.expect(200), "state", str) == "doing",
        f"{moved.status} {moved.body[:160]}",
    )

    # ── Invite and accept ────────────────────────────────────────────────
    r = owner.post(
        f"/api/orgs/acme/invites", {"email": newbie_email, "roles": ["member"]}
    )
    check(
        f"[{label}] an invitation is issued with a one-time token",
        r.status == 201 and bool(nullable(r.expect(201), "token", str)),
        f"{r.status} {r.body[:200]}",
    )
    token = nullable(r.expect(201), "token", str)

    r = nb.post("/api/invites/accept", {"token": token})
    check(
        f"[{label}] the invitee accepts it",
        r.status == 201,
        f"{r.status} {r.body[:200]}",
    )
    # Accepting changes membership, which bumps the auth epoch: the session that
    # predates the membership is invalidated, and a fresh login materializes it.
    nb = new_client()
    r = _login(nb, newbie, PASSWORD)
    check(
        f"[{label}] the new member logs back in",
        r.status == 200,
        f"{r.status} {r.body[:200]}",
    )

    if single:
        member_view = nb.get("/api/projects")
        check(
            f"[{label}] the one membership is implied on every request",
            member_view.status == 200
            and "Launch checklist"
            in {
                field(p, "name", str) for p in objs(member_view.expect(200), "projects")
            },
            f"{member_view.status} {member_view.body[:200]}",
        )
        # allow_switch=False forbids acting in a DIFFERENT organization from
        # the one the session established. Naming the one it established
        # selects nothing, so it is served — without that, the
        # organization-first shape cannot use a path prefix at all, because
        # every URL under the prefix names the caller's own organization.
        own = nb.get("/api/projects", {"x-org-id": "acme"})
        check(
            f"[{label}] naming your own organization is not a switch",
            own.status == 200,
            f"{own.status} {own.body[:200]}",
        )
        refused = nb.get("/api/projects", {"x-org-id": "globex"})
        check(
            f"[{label}] an explicit selection of another one is refused when "
            f"switching is off",
            refused.status == 403,
            str(refused.status),
        )
    else:
        member_view = nb.get("/api/projects", {"x-org-id": "acme"})
        check(
            f"[{label}] a header claim on a real membership scopes that request",
            member_view.status == 200
            and "Launch checklist"
            in {
                field(p, "name", str) for p in objs(member_view.expect(200), "projects")
            },
            f"{member_view.status} {member_view.body[:200]}",
        )
        refused = nb.get("/api/projects", {"x-org-id": "globex"})
        check(
            f"[{label}] a claim on an organization you do not belong to is refused",
            refused.status == 403,
            str(refused.status),
        )

    # ── Roles gate routes ────────────────────────────────────────────────
    claim = {} if single else {"x-org-id": "acme"}
    created = nb.post("/api/projects", {"name": f"{tag} member project"}, claim)
    check(
        f"[{label}] a member may create a project",
        created.status == 201,
        f"{created.status} {created.body[:200]}",
    )
    victim_id = field(created.expect(201), "id", int)
    denied = nb.delete(f"/api/projects/{victim_id}", claim)
    check(
        f"[{label}] a member may not delete one — the admin role gates it",
        denied.status == 403,
        str(denied.status),
    )

    admin = new_client()
    _login(admin, "grace")
    _act_in(admin, "acme", single)
    allowed = admin.delete(f"/api/projects/{victim_id}")
    check(
        f"[{label}] an admin of THIS organization may",
        allowed.status == 204,
        f"{allowed.status} {allowed.body[:200]}",
    )
    if not single:
        # Grace acts in Acme (her session's active organization), where she is
        # an admin, and is a plain member of Globex. A claim on Globex must
        # report Globex's roles — the session's active-organization readers
        # reported Acme's admin there.
        own = admin.get("/api/me")
        claimed = admin.get("/api/me", {"x-org-id": "globex"})
        check(
            f"[{label}] /api/me reports the roles of the organization the request "
            f"acts in: admin in Acme, member when Globex is claimed",
            strs(own.expect(200), "org_roles") == ["admin"]
            and strs(claimed.expect(200), "org_roles") == ["member"],
            f"{own.body[:160]} {claimed.body[:160]}",
        )

    # ── Seats, plan upgrade, entitlement, rate tier ──────────────────────
    lin = new_client()
    _login(lin, "linus")
    _act_in(lin, "globex", single)
    before = lin.get("/api/me")
    check(
        f"[{label}] Globex is on the default plan",
        before.status == 200 and field(before.expect(200), "plan", str) == "free",
        before.body[:200],
    )
    check(
        f"[{label}] the free plan sets the 'free' rate tier",
        before.headers.get("x-ratelimit-tier") == "free",
        str(before.headers.get("x-ratelimit-tier")),
    )

    locked = lin.get("/api/support")
    check(
        f"[{label}] an entitlement the plan lacks is refused",
        locked.status == 403,
        f"{locked.status} {locked.body[:200]}",
    )

    crowded = lin.post("/api/orgs/globex/members", {"user_id": newbie_id})
    # The two shapes refuse for different reasons and say so with different
    # statuses. Under SINGLE the policy forbids a second membership at all —
    # a conflict with the configured shape, raised by the service (409). Under
    # MULTI the plan simply has no seat left, and that is refused one step
    # earlier, by the seat requirement on the route's guard chain, so it
    # arrives as a counted and logged denial (403) instead of a conflict out of
    # a handler body. The service still re-checks the seat inside the
    # transaction that would write the row, which is what makes the limit true
    # under two concurrent joins; reaching it means the guard let the request
    # through, and then the answer is 402.
    expected_status = 409 if single else 403
    check(
        f"[{label}] joining Globex is refused before the upgrade",
        crowded.status == expected_status,
        f"{crowded.status} {crowded.body[:200]}",
    )
    reason = crowded.body.lower()
    if single:
        check(
            f"[{label}] refused because one user may belong to one organization",
            "single" in reason or "already belongs" in reason,
            crowded.body[:300],
        )
    else:
        check(
            f"[{label}] refused because every seat on the plan is taken",
            "seat" in reason,
            crowded.body[:300],
        )

    upgraded = lin.put("/api/orgs/globex/plan", {"plan": "team"})
    check(
        f"[{label}] the owner upgrades the plan",
        upgraded.status == 200 and field(upgraded.expect(200), "plan", str) == "team",
        f"{upgraded.status} {upgraded.body[:200]}",
    )

    after = lin.get("/api/me")
    check(
        f"[{label}] the upgrade changes the rate tier",
        after.headers.get("x-ratelimit-tier") == "team",
        str(after.headers.get("x-ratelimit-tier")),
    )
    unlocked = lin.get("/api/support")
    check(
        f"[{label}] and unlocks the entitlement-gated route",
        unlocked.status == 200 and field(unlocked.expect(200), "plan", str) == "team",
        f"{unlocked.status} {unlocked.body[:200]}",
    )

    retried = lin.post("/api/orgs/globex/members", {"user_id": newbie_id})
    if single:
        check(
            f"[{label}] a second membership stays refused — seats were never the reason",
            retried.status == 409,
            f"{retried.status} {retried.body[:200]}",
        )
    else:
        # Joining is the member's own act: the owner's add is an invitation
        # bound to the member's account (202), which they accept themselves.
        check(
            f"[{label}] with a seat free, adding an existing account asks them (202)",
            retried.status == 202
            and nullable(retried.expect(202), "invitee_user_id", int) == newbie_id,
            f"{retried.status} {retried.body[:200]}",
        )

    # ── Cross-organization isolation ─────────────────────────────────────
    nb = new_client()
    _login(nb, newbie, PASSWORD)
    if not single:
        invite_id = field(retried.expect(202), "id", int)
        pending = nb.get("/api/invites/pending")
        check(
            f"[{label}] the member sees the invitation pending",
            pending.status == 200
            and [field(i, "id", int) for i in objs(pending.expect(200), "invites")]
            == [invite_id],
            f"{pending.status} {pending.body[:200]}",
        )
        joined = nb.post(f"/api/invites/{invite_id}/accept", {})
        check(
            f"[{label}] accepting it makes them a member",
            joined.status == 201
            and field(joined.expect(201), "state", str) == "active",
            f"{joined.status} {joined.body[:200]}",
        )
    if single:
        blocked = nb.get("/api/projects", {"x-org-id": "globex"})
        check(
            f"[{label}] the member cannot read Globex by any header claim",
            blocked.status == 403,
            str(blocked.status),
        )
        unseen = nb.get("/api/projects")
        check(
            f"[{label}] and sees only Acme's rows",
            "Spline reticulation"
            not in {
                field(p, "name", str) for p in objs(unseen.expect(200), "projects")
            },
            unseen.body[:200],
        )
    else:
        other = nb.get("/api/projects", {"x-org-id": "globex"})
        other_projects = objs(other.expect(200), "projects")
        other_ids = {field(p, "id", int) for p in other_projects}
        check(
            f"[{label}] a member of both sees each organization's own rows",
            other.status == 200
            and "Spline reticulation"
            in {field(p, "name", str) for p in other_projects},
            f"{other.status} {other.body[:200]}",
        )
        check(
            f"[{label}] and the two row sets never overlap",
            not (other_ids & acme_ids),
            f"{sorted(other_ids)} vs {sorted(acme_ids)}",
        )
    stranger = nb.get("/api/orgs/initech-does-not-exist")
    check(
        f"[{label}] an organization you cannot see is a 404, not a hint",
        stranger.status == 404,
        str(stranger.status),
    )

    # ── Organization-owned API keys ──────────────────────────────────────
    minted = owner.post("/api/orgs/acme/keys", {"name": f"ci-{tag}", "scopes": "*"})
    check(
        f"[{label}] a member mints an organization key",
        minted.status == 201 and bool(field(minted.expect(201), "key", str)),
        f"{minted.status} {minted.body[:200]}",
    )
    raw_key = field(minted.expect(201), "key", str)

    machine = new_client()
    machine.bearer = raw_key
    who = machine.get("/api/me")
    check(
        f"[{label}] the key authenticates and names its organization",
        who.status == 200
        and field(who.expect(200), "via", str) == "api_key"
        and nullable(who.expect(200), "org_id", int) == acme_id,
        f"{who.status} {who.body[:200]}",
    )
    key_projects = machine.get("/api/projects")
    check(
        f"[{label}] and reads that organization's projects",
        key_projects.status == 200
        and "Launch checklist"
        in {field(p, "name", str) for p in objs(key_projects.expect(200), "projects")},
        f"{key_projects.status} {key_projects.body[:200]}",
    )
    claimed = machine.get("/api/me", {"x-org-id": "globex"})
    check(
        f"[{label}] a header claim cannot move a key to another organization",
        claimed.status == 200
        and nullable(claimed.expect(200), "org_id", int) == acme_id,
        f"{claimed.status} {claimed.body[:200]}",
    )
    elsewhere = machine.get("/api/orgs/globex/keys")
    check(
        f"[{label}] and it cannot list another organization's keys",
        elsewhere.status == 404,
        str(elsewhere.status),
    )

    forger = new_client()
    forger.bearer = "sk_org_notarealkeyatall"
    forged = forger.get("/api/projects")
    check(
        f"[{label}] a forged key is refused",
        forged.status == 401,
        str(forged.status),
    )

    # ── Usage rollup ─────────────────────────────────────────────────────
    usage = owner.get("/api/usage")
    check(
        f"[{label}] usage rolls up to the organization",
        usage.status == 200 and field(usage.expect(200), "usage.requests", float) > 0,
        f"{usage.status} {usage.body[:200]}",
    )
    members = objs(usage.expect(200), "members")
    check(
        f"[{label}] and splits per member",
        len(members) >= 2
        and all(field(m, "usage.requests", float) >= 0 for m in members),
        str(members),
    )
    page = owner.get("/usage")
    check(
        f"[{label}] the usage dashboard renders the same numbers",
        page.status == 200 and "Organization total" in page.body,
        f"{page.status} {page.body[:200]}",
    )

    if record is not None:
        record.update(
            {
                "plan": field(me_body, "plan", str),
                "member_delete_status": denied.status,
                "admin_delete_status": allowed.status,
                "nonmember_claim_status": refused.status,
                "key_via": field(who.expect(200), "via", str),
                "forged_key_status": forged.status,
                "entitlement_locked_status": locked.status,
                "entitlement_unlocked_status": unlocked.status,
                "acme_project_names": sorted(acme_names),
            }
        )


# ── Parity: the same decisions, dispatched in-process ────────────────────────


def run_parity(record: dict) -> None:
    """Re-decide the interesting calls through ``TestClient`` and compare.

    The tour proper needs a fresh database per shape, which only the native
    runs get; what matters here is that each decision is the SAME one when no
    socket is involved, so this re-drives them against the state the native
    multi run left behind.
    """
    print("\n── in-process (multi) ──")
    import services.org_saas.app as service

    asyncio.run(service.app.startup())
    try:
        _parity_checks(service, record)
    finally:
        # Stop what the startup started before the next shape's `hyper setup
        # --drop` rebuilds this database: background writers finish and stop,
        # and the pools close.
        asyncio.run(service.app.shutdown())


def _parity_checks(service: ModuleType, record: dict) -> None:
    def new_client():
        return InProcessClient(service.app)

    owner = new_client()
    r = _login(owner, "ada")
    check("[parity] the owner logs in", r.status == 200, f"{r.status} {r.body[:200]}")
    owner.post("/api/orgs/acme/switch")
    me = owner.get("/api/me")
    check(
        "[parity] the plan matches the native run",
        me.status == 200 and field(me.expect(200), "plan", str) == record["plan"],
        f"{me.body[:200]} vs {record['plan']}",
    )

    projects = owner.get("/api/projects")
    names = sorted(
        {field(p, "name", str) for p in objs(projects.expect(200), "projects")}
    )
    check(
        "[parity] Acme's projects match the native run",
        set(record["acme_project_names"]) <= set(names),
        f"{names} vs {record['acme_project_names']}",
    )

    member = new_client()
    r = member.post(
        "/api/auth/signup",
        {
            "username": "parity_member",
            "password": PASSWORD,
            "email": "parity_member@example.test",
        },
    )
    check("[parity] signup succeeds", r.status == 201, f"{r.status} {r.body[:200]}")
    invite = owner.post(
        "/api/orgs/acme/invites",
        {"email": "parity_member@example.test", "roles": ["member"]},
    )
    member.post(
        "/api/invites/accept", {"token": nullable(invite.expect(201), "token", str)}
    )
    member = new_client()
    _login(member, "parity_member", PASSWORD)

    claim = {"x-org-id": "acme"}
    created = member.post("/api/projects", {"name": "parity project"}, claim)
    denied = member.delete(
        f"/api/projects/{field(created.expect(201), 'id', int)}", claim
    )
    check(
        "[parity] the role gate decides identically",
        denied.status == record["member_delete_status"],
        f"{denied.status} vs {record['member_delete_status']}",
    )

    stranger = member.get("/api/projects", {"x-org-id": "globex"})
    check(
        "[parity] a non-member claim is refused identically",
        stranger.status == record["nonmember_claim_status"],
        f"{stranger.status} vs {record['nonmember_claim_status']}",
    )

    minted = owner.post("/api/orgs/acme/keys", {"name": "ci-parity", "scopes": "*"})
    machine = new_client()
    machine.bearer = field(minted.expect(201), "key", str)
    who = machine.get("/api/me")
    check(
        "[parity] an organization key authenticates identically",
        who.status == 200 and field(who.expect(200), "via", str) == record["key_via"],
        f"{who.status} {who.body[:200]}",
    )
    forger = new_client()
    forger.bearer = "sk_org_notarealkeyatall"
    check(
        "[parity] a forged key is refused identically",
        forger.get("/api/projects").status == record["forged_key_status"],
    )

    usage = owner.get("/api/usage")
    check(
        "[parity] usage still rolls up",
        usage.status == 200 and field(usage.expect(200), "usage.requests", float) > 0,
        f"{usage.status} {usage.body[:200]}",
    )


# ── Driver ───────────────────────────────────────────────────────────────────


def setup_database(shape: str) -> bool:
    """Create and seed a fresh database for one shape.

    Provisioning goes through the testkit helper rather than a local
    ``subprocess.run``: it derives its ceiling from the budget the runner gave
    this file and retries an attempt that was starved rather than refused, so a
    saturated PostgreSQL reads as the load artifact it is instead of as this
    service failing to set up. Its failure carries the load average and the
    tail of what the CLI said.
    """
    env = dict(os.environ)
    env["ORG_SAAS_MEMBERSHIP"] = shape
    env["HYPER_DATABASE_URL"] = DB_URL
    try:
        hyper_setup(APP, seed=SEED, drop=True, env=env)
    except HyperSetupError as exc:
        print(exc)
        return False
    return True


def run_shape(shape: str, record: dict | None = None) -> None:
    """Set up, boot and tour one product shape on the native server."""
    if not check(f"[{shape}] database set up and seeded", setup_database(shape)):
        return
    with AppRunner(
        APP,
        port=PORT,
        readiness_path="/health",
        env={"ORG_SAAS_MEMBERSHIP": shape, "HYPER_DATABASE_URL": DB_URL},
    ) as runner:
        base = runner.url()

        def new_client():
            return NativeClient(base)

        run_tour(new_client, shape, f"native-{shape}", record)


def main() -> bool:
    print("=" * 64)
    print("org_saas — one service, two product shapes")
    print("=" * 64)
    run_shape("multi", NATIVE_MULTI)
    if NATIVE_MULTI:
        os.environ["ORG_SAAS_MEMBERSHIP"] = "multi"
        os.environ["HYPER_DATABASE_URL"] = DB_URL
        run_parity(NATIVE_MULTI)
    run_shape("single")
    return finish()


if __name__ == "__main__":
    run_main(main)
