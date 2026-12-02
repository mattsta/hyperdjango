"""
OrgSaaS — one workspace product, two shapes, from one organization policy.

The canonical demonstration of ``hyperdjango.orgs``: projects, tasks and
comments owned by organizations, with members, per-organization roles,
invitations, organization-owned API keys, plans with seats and entitlements,
usage that rolls up from the member to the organization, and a plan-driven rate
tier. Every one of those is the framework's, not this service's — the only
application code here is the domain and the pages.

The shape is a single configuration value (``ORG_SAAS_MEMBERSHIP``), turned
into an ``OrgPolicy`` by :func:`build_policy` and handed to
``install_organizations``:

``multi`` (default)
    Open signup, a personal organization per user, membership in as many
    organizations as you like, switching between them.

``single``
    Invitation-only, exactly one organization per user, no switching.

Nothing below branches on the shape except :func:`build_policy` and the two
onboarding routes whose wording differs. The models, the guards, the admin and
the API are identical, which is the claim the layer makes.

Run (setup + seed + serve on the registry's port):
    uv run hyper service run org_saas

Or, with the shape flipped:
    ORG_SAAS_MEMBERSHIP=single uv run hyper service run org_saas
"""

import sys
from pathlib import Path

from hyperdjango import BaseModel as ValidatedModel
from hyperdjango import HTTPException, HyperApp, Response
from hyperdjango.admin import HyperAdmin
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.signin import (
    AccountTemplates,
    RegisterBody,
    SignInBody,
    mount_account_routes,
    register,
    sign_in,
    sign_out,
)
from hyperdjango.auth.user import PrincipalVia, usernames_for
from hyperdjango.conf import DEFAULTS, get_setting
from hyperdjango.database import get_db
from hyperdjango.guard import Require, guard
from hyperdjango.metering import MeterEngine
from hyperdjango.openapi import mount_docs
from hyperdjango.orgs import (
    HTTP_REQUESTS_METER,
    Enforcement,
    Limit,
    Organization,
    OrgPolicy,
    OrgShape,
    Plan,
    PlanRegistry,
    check_limit,
    current_org,
    current_plan,
    install_organizations,
    request_has_org_perm,
    request_org_roles,
    require_org_id,
    seats_available,
    usage_report,
)
from hyperdjango.orgs.keys import OrgAPIKey
from hyperdjango.orgs.metering import HTTP_REQUESTS_DIMENSIONS
from hyperdjango.orgs.roster import ROSTER_MAX_PAGE
from hyperdjango.ratelimit import RateLimit, TieredRateLimitMiddleware
from hyperdjango.services_registry import get_service
from hyperdjango.services_runner import app_database_url
from hyperdjango.types import JSONValue
from hyperdjango.validation.core.fields import Field as VField
from hyperdjango.web_stack import WebProfile, use_web_stack
from services.org_saas.config import OrgSaasSiteConfig, load_org_saas_config
from services.org_saas.models import (
    COMMENT_BODY_MAX,
    PROJECT_NAME_MAX,
    PROJECT_SUMMARY_MAX,
    TASK_TITLE_MAX,
    Comment,
    Project,
    Task,
    TaskState,
)

_APP_DIR = Path(__file__).resolve().parent

CONFIG = load_org_saas_config()

DEFAULTS["DATABASE_URL"] = app_database_url("org_saas")

# ── The two product shapes ───────────────────────────────────────────────────


ONBOARDING_PATH = "/onboarding"
"""The page a user with no organization is sent to, and may always reach."""

ONBOARDING_PATHS: tuple[str, ...] = (ONBOARDING_PATH, "/logout")
"""What an account that belongs to nothing yet may still reach under
``require_org``: the page telling it how to get an organization, and the way
back out. ``install_organizations`` adds the JSON routes that do the joining.
"""


def build_policy(config: OrgSaasSiteConfig) -> OrgPolicy:
    """Turn the configured shape into the policy the framework enforces.

    Explicit rather than settings-driven: the service owns one configuration
    surface (``ORG_SAAS_*``), and the mapping from "which product is this" to
    the seven policy knobs is the interesting part — worth reading in one place
    and worth testing directly.

    The shapes differ on ``require_org``, and for a reason worth reading.

    Organization-first means an authenticated request that resolves to no
    organization is a mistake, so ``require_org`` denies it in the tenant
    middleware, ahead of every route. Onboarding is the one thing that has to
    happen before a user has an organization, so the routes it needs are named
    in ``exempt_paths``: the onboarding page, sign-out, and — added by
    ``install_organizations`` itself — ``/api/orgs/`` and ``/api/invites/``.
    Everything else stays closed. An exempt path grants no organization; it
    only declines to deny, and an unscoped ``TenantMixin`` query under
    ``TENANT_STRICT`` still returns nothing.

    The multi-membership shape leaves ``require_org`` False: every account gets
    a personal organization at signup, so "no organization" is a transient
    state rather than an error, and the per-route ``Require.org_member()``
    guards already refuse the requests that need one.
    """
    if config.is_single:
        return OrgPolicy.preset(OrgShape.ORG_FIRST, exempt_paths=ONBOARDING_PATHS)
    return OrgPolicy.preset(OrgShape.WORKSPACES)


POLICY = build_policy(CONFIG)

# ── Plans ────────────────────────────────────────────────────────────────────
# Declared in code and never stored: a subscription period only names one of these.
# Seats bind adding members, entitlements gate features, the metered limit
# projects onto the organization's meter account, and rate_tier drives the
# limiter below.

PLANS = PlanRegistry()
PLANS.register(
    Plan(
        name="free",
        seats=2,
        entitlements=frozenset({"api_keys"}),
        limits=(
            Limit("projects", 3, enforcement=Enforcement.REJECT),
            Limit(
                "http_requests",
                50_000,
                enforcement=Enforcement.WARN,
                meter=HTTP_REQUESTS_METER,
                dimension="requests",
            ),
        ),
        rate_tier="free",
        rate_limit=RateLimit(CONFIG.rate_limit_free, CONFIG.rate_limit_window_seconds),
    ),
    default=True,
)
PLANS.register(
    Plan(
        name="team",
        seats=5,
        entitlements=frozenset({"api_keys", "priority_support"}),
        limits=(
            Limit("projects", 50, enforcement=Enforcement.REJECT),
            Limit(
                "http_requests",
                500_000,
                enforcement=Enforcement.WARN,
                meter=HTTP_REQUESTS_METER,
                dimension="requests",
            ),
        ),
        rate_tier="team",
        rate_limit=RateLimit(CONFIG.rate_limit_team, CONFIG.rate_limit_window_seconds),
    )
)
PLANS.register(
    Plan(
        name="business",
        seats=0,
        entitlements=frozenset({"api_keys", "priority_support", "audit_export"}),
        limits=(
            Limit("projects", -1, enforcement=Enforcement.WARN),
            Limit(
                "http_requests",
                5_000_000,
                enforcement=Enforcement.WARN,
                meter=HTTP_REQUESTS_METER,
                dimension="requests",
            ),
        ),
        rate_tier="business",
        rate_limit=RateLimit(
            CONFIG.rate_limit_business, CONFIG.rate_limit_window_seconds
        ),
    )
)

# ── Application ──────────────────────────────────────────────────────────────

app = HyperApp(
    title="OrgSaaS",
    database=get_setting("DATABASE_URL"),
    templates=str(_APP_DIR / "templates"),
    site_config=CONFIG,
    debug=get_setting("DEBUG"),
)

# The JSON API authenticates with a session cookie or an organization API key,
# and a session cookie is ambient: a cross-site page can make the browser send
# it, so a cookie-carrying write under /api/ is CSRF-checked like a form post
# and the page's script echoes the token. A machine caller presenting only its
# key (Authorization or X-API-Key, no session cookie) is let through by the
# CSRF middleware's key-only rule, which is why /api/ needs no exemption.
auth = SessionAuth.from_settings()
use_web_stack(
    app,
    WebProfile.BROWSER,
    session=auth,
)

admin = HyperAdmin(
    app,
    prefix="/admin",
    title="OrgSaaS Admin",
)


_engine = MeterEngine(app.db)

orgs = install_organizations(
    app,
    policy=POLICY,
    plans=PLANS,
    api_key_model=OrgAPIKey,
    meter_engine=_engine,
    admin=admin,
    routes_prefix="/api",
)

# After the installation, so it reads the organization the resolver established
# and the plan that organization is on. The plan's rate_tier decides the
# bucket; no group is ever consulted.
app.use(TieredRateLimitMiddleware.from_plans(PLANS))


# ── Shared helpers ───────────────────────────────────────────────────────────


class ProjectBody(ValidatedModel):
    name: str = VField(min_length=1, max_length=PROJECT_NAME_MAX)
    summary: str = VField(default="", max_length=PROJECT_SUMMARY_MAX)


class TaskBody(ValidatedModel):
    title: str = VField(min_length=1, max_length=TASK_TITLE_MAX)


class TaskStateBody(ValidatedModel):
    state: TaskState


class CommentBody(ValidatedModel):
    body: str = VField(min_length=1, max_length=COMMENT_BODY_MAX)


@app.context_processor
def _shape_context(request) -> dict[str, str | bool]:
    """What every page of this deployment shows about its shape: whether
    accounts hold one organization or many, and whether they can switch."""
    return {"shape": CONFIG.membership, "can_switch": POLICY.allow_switch}


def _render(request, template: str, ctx: dict, status: int = 200):
    """Render a page for this request: the platform's context processors (the
    user, the CSRF token the forms echo, flash messages) and the shape above,
    under the handler's own context."""
    return app.render(template, ctx, status, request=request)


def _home_for(request) -> str:
    """Where a browser goes once signed in.

    An account with no organization cannot be sent to the dashboard: under
    ``require_org`` the tenant middleware denies it ahead of the route. Send it
    to the page that explains how to get one, which the policy exempts.
    """
    return "/" if request.user.org_id is not None else ONBOARDING_PATH


def _signed_in_payload(request) -> dict[str, JSONValue]:
    """The organizational half of a fresh session, as the API reports it: the
    memberships, the active organization and its roles the session enricher
    ``install_organizations`` registered materialized at sign-in."""
    session = request.session
    return {
        "active_org_id": session["active_org_id"],
        "orgs": session["orgs"],
        "org_roles": session["org_roles"],
    }


async def _usage_report(org_id: int) -> dict[str, JSONValue]:
    """This month's request usage: the organization total and each member's share.

    The platform's report, which flushes this process's meter buffer before it
    reads — the request asking for the report is itself one of the events a
    straight read of the tables would have left out.
    """
    report = await usage_report(
        _engine, org_id, HTTP_REQUESTS_METER, HTTP_REQUESTS_DIMENSIONS
    )
    return report.to_json()


async def _members_of(org_id: int) -> list[dict]:
    """The organization's members with the roles they hold inside it.

    The layer's own roster read (``OrgService.roster``): one page with the
    accounts and the roles the organization conferred, the same handful of
    statements for one member and for a thousand — the page this renders is
    the first ``ROSTER_MAX_PAGE`` members by id. It is the one implementation
    of "which roles did THIS organization confer", the rule the JSON roster
    serves too, so the two cannot drift.
    """
    page = await orgs.roster(org_id, limit=ROSTER_MAX_PAGE)
    return [
        {
            "user_id": entry.user_id,
            "username": entry.username or str(entry.user_id),
            "state": entry.state.value,
            "roles": list(entry.roles),
        }
        for entry in page.items
    ]


# ── Exception handling ───────────────────────────────────────────────────────
# Deliberately NO catch-all ``@app.exception_handler(Exception)``. The service's
# typed failures — a plan's seats exhausted, a policy the shape forbids, a
# caller who may not act — are registered with the exception layer by the
# organizations package and already carry accurate statuses (409, 403). A
# handler for ``Exception`` sits in front of that registry and turns every one
# of them into an opaque 500, so the one line that looks like good hygiene is
# what would break the API's error contract. Anything genuinely unhandled is
# already logged and answered as a 500 by the framework.


# ── JSON: accounts ───────────────────────────────────────────────────────────


@app.post("/api/auth/signup")
async def api_signup(request, body: RegisterBody):
    """Create an account and log in.

    Open in both shapes — what differs is what an account can *do*: under
    ``single`` a new user belongs to nothing until an invitation is accepted,
    and organization creation is refused by the signup policy; under ``multi``
    the personal-organization hook gives the new user an organization of their
    own. The configured password policy is the only password rule.
    """
    result = await register(
        request, body.username, body.password, auth=auth, email=body.email
    )
    return result.apply(
        Response.json(
            {
                "id": result.user.id,
                "username": result.user.username,
                **_signed_in_payload(request),
            },
            status=201,
        )
    )


@app.post("/api/auth/login")
async def api_login(request, creds: SignInBody):
    """Log in, materializing memberships and roles into the session.

    ``sign_in`` counts the attempt against the login lockout before the
    password is checked, verifies in constant time whether or not the account
    exists, and writes the outcome to the security log.
    """
    result = await sign_in(request, creds.username, creds.password, auth=auth)
    if not result.ok:
        return result.refusal()
    return result.apply(
        Response.json({"ok": True, "id": result.user.id, **_signed_in_payload(request)})
    )


@app.post("/api/auth/logout")
async def api_logout(request):
    """Drop the session."""
    signed_out = await sign_out(request, auth=auth)
    return signed_out.apply(Response.json({"ok": True}))


@app.get("/api/me")
@guard(Require.authenticated())
async def api_me(request):
    """Who this request is, where it acts, and under what plan.

    Answers for a session caller and for an API key alike: the principal is one
    type, so this handler has no branch for the machine case beyond naming it.
    """
    user = request.user
    org = current_org()
    payload: dict[str, object] = {
        "org_id": None if org is None else org.tenant_id,
        "via": user.via,
        "user_id": user.id,
        "org_roles": sorted(request_org_roles(request)),
    }
    if user.via is PrincipalVia.SESSION:
        payload["username"] = user.username
        payload["orgs"] = [entry.to_session() for entry in user.orgs]
    else:
        # A key principal: what its scopes let it do.
        payload["scopes"] = sorted(user.scopes)
    if org is not None:
        plan = await current_plan(org.tenant_id, PLANS)
        payload["plan"] = plan.name
        payload["rate_tier"] = plan.rate_tier
        payload["entitlements"] = sorted(plan.entitlements)
    return payload


# ── JSON: the workspace ──────────────────────────────────────────────────────


@app.get("/api/projects")
@guard(Require.org_member())
async def api_projects(request):
    """List the organization's projects.

    No organization filter appears anywhere: the rows are already scoped. A key
    from another organization reaching this handler sees that organization's
    projects and nothing else, for the same reason.
    """
    projects = await Project.objects.order_by("-id").all()
    return {
        "org_id": require_org_id(),
        "projects": [
            {"id": p.id, "name": p.name, "summary": p.summary} for p in projects
        ],
    }


@app.post("/api/projects")
@guard(Require.org_member())
async def api_project_create(request, data: ProjectBody):
    """Create a project, inside the plan's project cap."""
    org_id = require_org_id()
    current = await Project.objects.count()
    allowed, remaining, enforcement = await check_limit(
        org_id, "projects", current, PLANS, db=get_db()
    )
    if not allowed:
        plan = await current_plan(org_id, PLANS)
        raise HTTPException(
            409,
            f"The {plan.name!r} plan allows {current} project(s). "
            f"Upgrade the plan to add more.",
        )
    project = await Project.objects.create(
        name=data.name,
        summary=data.summary,
        created_by_user_id=request.user.id,
    )
    return Response.json(
        {
            "id": project.id,
            "name": project.name,
            "summary": project.summary,
            "remaining": None if remaining == float("inf") else remaining - 1,
            "enforcement": enforcement.value,
        },
        status=201,
    )


@app.delete("/api/projects/{project_id:int}")
@guard(Require.org_role("admin"))
async def api_project_delete(request, project_id: int):
    """Delete a project — administrators of THIS organization only."""
    deleted = await Project.objects.filter(id=project_id).delete()
    if not deleted:
        raise HTTPException(404, "Project not found")
    return Response(status=204)


@app.get("/api/projects/{project_id:int}/tasks")
@guard(Require.org_member())
async def api_tasks(request, project_id: int):
    """List a project's tasks."""
    if await Project.objects.filter(id=project_id).first() is None:
        raise HTTPException(404, "Project not found")
    tasks = await Task.objects.filter(project_id=project_id).order_by("id").all()
    return {
        "project_id": project_id,
        "tasks": [
            {
                "id": t.id,
                "title": t.title,
                "state": t.state.value,
                "assignee_user_id": t.assignee_user_id,
            }
            for t in tasks
        ],
    }


@app.post("/api/projects/{project_id:int}/tasks")
@guard(Require.org_member())
async def api_task_create(request, project_id: int, data: TaskBody):
    """Add a task to a project."""
    if await Project.objects.filter(id=project_id).first() is None:
        raise HTTPException(404, "Project not found")
    task = await Task.objects.create(project_id=project_id, title=data.title)
    return Response.json(
        {"id": task.id, "title": task.title, "state": task.state.value}, status=201
    )


@app.post("/api/tasks/{task_id:int}/state")
@guard(Require.org_member())
async def api_task_state(request, task_id: int, data: TaskStateBody):
    """Move a task along."""
    state = data.state
    changed = await Task.objects.filter(id=task_id).update(state=state)
    if not changed:
        raise HTTPException(404, "Task not found")
    return {"id": task_id, "state": state.value}


@app.post("/api/tasks/{task_id:int}/comments")
@guard(Require.org_member())
async def api_comment_create(request, task_id: int, data: CommentBody):
    """Comment on a task."""
    if await Task.objects.filter(id=task_id).first() is None:
        raise HTTPException(404, "Task not found")
    comment = await Comment.objects.create(
        task_id=task_id,
        author_user_id=request.user.id,
        body=data.body,
    )
    return Response.json({"id": comment.id, "body": comment.body}, status=201)


@app.get("/api/tasks/{task_id:int}/comments")
@guard(Require.org_member())
async def api_comments(request, task_id: int):
    """Read a task's comments."""
    rows = await Comment.objects.filter(task_id=task_id).order_by("id").all()
    return {
        "task_id": task_id,
        "comments": [
            {"id": c.id, "author_user_id": c.author_user_id, "body": c.body}
            for c in rows
        ],
    }


@app.get("/api/support")
@guard(Require.org_member(), Require.entitlement("priority_support"))
async def api_support(request):
    """A feature the plan has to include — the entitlement gate.

    Entitlements are plan flags, so this route unlocks the moment the
    organization upgrades and locks again the moment it downgrades, with no
    role, group or permission involved. The gate is a guard requirement rather
    than a handler check, so the refusal is counted and logged like every other
    denial and the handler only ever runs for a caller entitled to it.
    """
    org_id = require_org_id()
    plan = await current_plan(org_id, PLANS)
    return {
        "org_id": org_id,
        "plan": plan.name,
        "channel": "priority",
        "response_target_hours": 4,
    }


@app.get("/api/usage")
@guard(Require.org_member())
async def api_usage(request):
    """This month's requests: the organization total and the per-member split."""
    return await _usage_report(require_org_id())


# ── Pages ────────────────────────────────────────────────────────────────────


# The sign-in, sign-up, sign-out and password pages are the platform's
# account routes rendering this service's templates; a signed-in browser goes
# to the dashboard, or to onboarding when it belongs to no organization yet.
mount_account_routes(
    app,
    auth=auth,
    templates=AccountTemplates(login="login.html", register="register.html"),
    json=False,
    prefix="",
    redirect_to=_home_for,
)


@app.get("/")
@guard(Require.authenticated(redirect_url="/login"))
async def dashboard(request):
    """The workspace: the organizations you belong to, and this one's projects."""
    user = request.user
    org = current_org()
    if org is None:
        return Response.redirect(ONBOARDING_PATH)
    projects = await Project.objects.order_by("-id").all()
    record = await Organization.objects.filter(id=org.tenant_id).first()
    plan = await current_plan(org.tenant_id, PLANS)
    return _render(
        request,
        "dashboard.html",
        {
            "org": record,
            "orgs": list(user.orgs),
            "roles": sorted(request_org_roles(request)),
            "projects": projects,
            "plan": plan,
        },
    )


@app.get(ONBOARDING_PATH)
@guard(Require.authenticated(redirect_url="/login"))
async def onboarding_page(request):
    """How to get an organization, for an account that has none yet.

    One of the paths the policy exempts from ``require_org``, so it is
    reachable from the state it exists to explain — a user who belongs to
    nothing is denied everywhere else, including the dashboard.
    """
    user = request.user
    if current_org() is not None:
        return Response.redirect("/")
    return _render(
        request,
        "onboarding.html",
        {"invite_only": CONFIG.is_single},
    )


@app.get("/members")
@guard(Require.org_member())
async def members_page(request):
    """Who is in this organization, what they may do, and how to invite more."""
    org_id = require_org_id()
    record = await Organization.objects.filter(id=org_id).first()
    members = await _members_of(org_id)
    plan = await current_plan(org_id, PLANS)
    active = sum(1 for m in members if m["state"] == "active")
    return _render(
        request,
        "members.html",
        {
            "org": record,
            "members": members,
            "plan": plan,
            "active_members": active,
            "seat_available": await seats_available(org_id, PLANS, active, db=get_db()),
        },
    )


@app.get("/usage")
@guard(Require.org_member())
async def usage_page(request):
    """The usage dashboard: the organization's total, and each member's share."""
    org_id = require_org_id()
    record = await Organization.objects.filter(id=org_id).first()
    report = await _usage_report(org_id)
    plan = await current_plan(org_id, PLANS)
    limit = plan.limit_for("http_requests")
    return _render(
        request,
        "usage.html",
        {
            "org": record,
            "report": report,
            "plan": plan,
            "limit": None if limit is None else limit.value,
        },
    )


@app.get("/plan")
@guard(Require.org_member())
async def plan_page(request):
    """The current plan, and every plan it could become."""
    org_id = require_org_id()
    record = await Organization.objects.filter(id=org_id).first()
    plan = await current_plan(org_id, PLANS)
    return _render(
        request,
        "plan.html",
        {
            "org": record,
            "plan": plan,
            "plans": sorted(PLANS, key=lambda p: p.seats or 10_000),
            "can_change": request_has_org_perm(request, "subscription.change"),
        },
    )


@app.get("/keys")
@guard(Require.org_member())
async def keys_page(request):
    """The organization's API keys, and the one form that mints another."""
    org_id = require_org_id()
    record = await Organization.objects.filter(id=org_id).first()
    rows = await OrgAPIKey.objects.filter(org_id=org_id).order_by("id").all()
    names = await usernames_for(
        {k.created_by_user_id for k in rows if k.created_by_user_id}
    )
    return _render(
        request,
        "keys.html",
        {
            "org": record,
            "keys": [
                {
                    "id": k.id,
                    "name": k.name,
                    "prefix": k.key_prefix,
                    "active": k.is_active,
                    "creator": names.get(k.created_by_user_id, "—"),
                    "last_used_at": k.last_used_at,
                }
                for k in rows
            ],
            "minted": request.query("minted") or "",
        },
    )


# ── Health, docs, admin ──────────────────────────────────────────────────────

app.mount_health()
app.mount_version()
mount_docs(app)

admin.register(
    Project,
    list_display=["id", "name", "tenant_id", "created_by_user_id", "created_at"],
    search_fields=["name"],
)
admin.register(
    Task,
    list_display=["id", "title", "state", "project_id", "tenant_id"],
    list_filter=["state"],
    search_fields=["title"],
)
admin.register(
    Comment,
    list_display=["id", "task_id", "author_user_id", "created_at"],
)


async def cross_org_project_count() -> int:
    """Every project in the deployment, ignoring the tenant scope.

    The one sanctioned way past isolation, spelled out so it is obvious where
    it happens: operator reporting, never a request path.
    """
    return await Project.objects.unscoped().count()


if __name__ == "__main__":
    _port = int(sys.argv[1]) if len(sys.argv) > 1 else get_service("org_saas").port
    app.run(port=_port)
