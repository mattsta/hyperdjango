"""
Multi-Tenant SaaS — project management on the organizational user layer.

The organization is the tenant. Membership, per-organization roles, plans and
seats, organization-owned API keys and the membership-verified tenant resolver
all come from ``hyperdjango.orgs``; this service adds only its own product:
projects, tasks, comments, an audit trail and per-organization statistics.

What that buys, concretely:

  - ``install_organizations`` puts a resolver in front of every request that
    scopes it to an organization the caller is verified to belong to. An
    ``X-Org-ID`` naming someone else's organization is refused, never served.
  - Projects, tasks and comments are ``TenantMixin`` models, so
    ``WHERE tenant_id = $N`` is injected for them and a query with no
    organization matches nothing.
  - Roles are per-organization RBAC grants (owner / admin / member / billing),
    checked with ``Require.org_role`` — a user can be an owner in one
    organization and a read-only member in another.
  - Membership and key administration are the framework's own routes, mounted
    under ``/api/orgs/`` by the installer.
  - Accounts are platform users; ``mount_account_routes`` serves login,
    logout and password change (accounts are provisioned by each
    organization's administrators, so there is no open registration). Request
    bodies are declared by type: validated before the handler runs, documented
    in OpenAPI, refused with the unified 400.

Run:
    uv run hyper service run multi_tenant

Product routes (an organization is resolved from the session, or from an
``X-Org-ID`` header naming one of the caller's own memberships):
    POST /auth/login                → Log in; the session materializes memberships
    POST /auth/logout               → Drop the session
    POST /auth/password             → Change own password
    GET  /api/me                    → The session's memberships and active roles
    GET  /api/projects/             → List projects
    POST /api/projects/             → Create a project (owner/admin/member)
    GET  /api/projects/{id}         → Project detail
    GET  /api/tasks/                → List tasks (filterable)
    POST /api/tasks/                → Create a task (owner/admin/member)
    PATCH /api/tasks/{id}           → Update a task (owner/admin/member)
    GET  /api/tasks/{id}/comments/  → List comments on a task
    POST /api/tasks/{id}/comments/  → Add a comment
    PATCH /api/comments/{id}        → Edit own comment (author by account id, owner or admin)
    DELETE /api/comments/{id}       → Delete own comment (author by account id, owner or admin)
    GET  /api/stats                 → Per-organization usage and plan
    GET  /api/audit-log             → Audit trail (owner/admin)

Organization routes come from the framework (``/api/orgs/``): membership,
roles, invitations, API keys, usage and plan.

Operator routes (cross-organization, superuser session, explicitly unscoped):
    GET  /api/operator/organizations
    GET  /api/operator/stats
    POST /api/operator/organizations/{id}/suspend
    POST /api/operator/organizations/{id}/unsuspend
    GET  /api/operator/isolation-demo
"""

import enum

from hyperdjango import HTTPException, HyperApp, Response
from hyperdjango.admin import HyperAdmin
from hyperdjango.audit import (
    ActivityEvent,
    EntityRef,
    activity,
    actor_of,
    record_activity,
)
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.signin import mount_account_routes
from hyperdjango.auth.user import User
from hyperdjango.body import QueryParams
from hyperdjango.conf import DEFAULTS, get_setting
from hyperdjango.enums import Enum
from hyperdjango.guard import Require, guard
from hyperdjango.logging import logger
from hyperdjango.metering import MeterEngine, set_meter_engine
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, row_id_ceiling
from hyperdjango.openapi import mount_docs
from hyperdjango.orgs import (
    Limit,
    Membership,
    Organization,
    Plan,
    PlanRegistry,
    current_plan,
    in_service,
    install_organizations,
    lifecycle_statuses,
    org_context,
    out_of_service,
    request_org_roles,
    require_org_id,
)
from hyperdjango.orgs.keys import OrgAPIKey
from hyperdjango.orgs.models import SUSPENSION
from hyperdjango.ratelimit import RateLimitMiddleware
from hyperdjango.rest import CursorPagination
from hyperdjango.services_registry import get_service
from hyperdjango.services_runner import app_database_url
from hyperdjango.standalone_middleware import (
    CORSMiddleware,
)
from hyperdjango.tenancy import TenantMixin
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from hyperdjango.web_stack import WebProfile, use_web_stack
from services.multi_tenant.config import load_multi_tenant_config

# Set per-app defaults (DEFAULTS tier — env vars still override)
DEFAULTS["DATABASE_URL"] = app_database_url("multi_tenant")

DATABASE_URL = get_setting("DATABASE_URL")

CONFIG = load_multi_tenant_config()
POLICY = CONFIG.org_policy()

app = HyperApp(
    title="Multi-Tenant SaaS",
    database=DATABASE_URL,
    debug=get_setting("DEBUG"),
    site_config=CONFIG,
)


# ---------------------------------------------------------------------------
# Plans — declared in code, bound to an organization by a subscription period
# ---------------------------------------------------------------------------

# One metered limit per plan, projected onto the organization's meter account
# by ``set_plan`` and enforced by metering on every request the installed
# metering middleware records. Seats are enforced by OrgService on every path
# that adds an active member.
PLANS = PlanRegistry()
PLANS.register(
    Plan(
        name="free",
        seats=3,
        entitlements=frozenset({"projects"}),
        limits=(
            Limit(
                "http_requests",
                50_000,
                meter="http_requests",
                dimension="requests",
            ),
        ),
    ),
    default=True,
)
PLANS.register(
    Plan(
        name="pro",
        seats=10,
        entitlements=frozenset({"projects", "audit_log"}),
        limits=(
            Limit(
                "http_requests",
                500_000,
                meter="http_requests",
                dimension="requests",
            ),
        ),
    )
)
PLANS.register(
    Plan(
        name="enterprise",
        seats=0,
        entitlements=frozenset({"projects", "audit_log", "sso"}),
        # Sold by contract: the operator binds it, a tenant cannot pick it.
        self_serve=False,
        limits=(
            Limit(
                "http_requests",
                -1,
                meter="http_requests",
                dimension="requests",
            ),
        ),
    )
)


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class TaskState(Enum):
    TODO = "todo"
    IN_PROGRESS = "in_progress"
    IN_REVIEW = "in_review"
    DONE = "done"


class Priority(Enum):
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    CRITICAL = "critical"


class ProjectState(Enum):
    ACTIVE = "active"
    ARCHIVED = "archived"


class Project(TenantMixin, TimestampMixin, Model):
    """Project inside an organization. Auto-scoped by the resolved tenant."""

    class Meta:
        table = "mt_projects"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()
    description: str = Field(default="")
    state: ProjectState = Field(default=ProjectState.ACTIVE)


class Task(TenantMixin, TimestampMixin, Model):
    """Task within a project. Auto-scoped by the resolved tenant."""

    class Meta:
        table = "mt_tasks"

    id: int = Field(primary_key=True, auto=True)
    project_id: int = Field(foreign_key=Project)
    title: str = Field()
    description: str = Field(default="")
    state: TaskState = Field(default=TaskState.TODO)
    priority: Priority = Field(default=Priority.NORMAL)
    assignee: str = Field(default="")


class Comment(TenantMixin, TimestampMixin, Model):
    """Comment on a task. Auto-scoped by the resolved tenant.

    The author is the platform account that wrote it, by id — a username is not
    an identity (an account can be renamed, and a freed name taken by someone
    else), so who may edit a comment is decided by this key and the name shown
    for it is read through a join. ``SET NULL``: a discussion outlives the
    account that took part in it; a comment whose author is gone is editable by
    an organization admin only.
    """

    class Meta:
        table = "mt_comments"

    id: int = Field(primary_key=True, auto=True)
    task_id: int = Field(foreign_key=Task)
    author_id: int | None = Field(
        default=None, foreign_key=User, on_delete="SET NULL", index=True
    )
    body: str = Field(default="")


# ---------------------------------------------------------------------------
# Request bodies — a handler names one as a parameter's type; dispatch reads
# and validates it, OpenAPI documents it, and a refusal is the unified 400.
# ---------------------------------------------------------------------------


class ProjectIn(BaseModel):
    name: str = VField(min_length=1, max_length=200, strip_whitespace=True)
    description: str = VField(default="", max_length=5000)


#: The largest id the project table's key holds: a project id an input names
#: past it names no project and is refused by name, not bound.
_PROJECT_ID_MAX = row_id_ceiling(Project)


class TaskIn(BaseModel):
    project_id: int = VField(ge=1, le=_PROJECT_ID_MAX)
    title: str = VField(min_length=1, max_length=300, strip_whitespace=True)
    description: str = VField(default="", max_length=5000)
    priority: Priority = VField(default=Priority.NORMAL)
    assignee: str = VField(default="", max_length=150)


class TaskPatch(BaseModel):
    """A partial task update: every field optional, at least one present."""

    title: str | None = VField(default=None, min_length=1, max_length=300)
    description: str | None = VField(default=None, max_length=5000)
    state: TaskState | None = VField(default=None)
    priority: Priority | None = VField(default=None)
    assignee: str | None = VField(default=None, max_length=150)


class TaskListQuery(QueryParams):
    """GET /api/tasks/ — the filters. An empty value is no filter."""

    project_id: int | None = VField(default=None, ge=1, le=_PROJECT_ID_MAX)
    state: TaskState | None = None


class CommentIn(BaseModel):
    body: str = VField(min_length=1, max_length=10_000, strip_whitespace=True)


class SuspensionIn(BaseModel):
    reason: str = VField(default="", max_length=500)


# ---------------------------------------------------------------------------
# Middleware — the installation order the organization layer requires
# ---------------------------------------------------------------------------

auth = SessionAuth.from_settings()
use_web_stack(
    app,
    WebProfile.API,
    session=auth,
    cors=CORSMiddleware(
        origins=["*"],
        methods=["GET", "POST", "PATCH", "DELETE"],
        headers=["Content-Type", "X-Org-ID", "X-API-Key", "Authorization"],
    ),
)

mount_docs(
    app,
    title="Multi-Tenant SaaS API",
    version="2.0.0",
    description="Project management SaaS on the organizational user layer",
)

admin = HyperAdmin(
    app,
    prefix="/admin",
    title="Multi-Tenant Admin",
)


# The process's meter engine, installed (and pinned for the serve) through the
# platform's one installer.
meter_engine = MeterEngine(app.db)
set_meter_engine(meter_engine)

# One call installs the API-key middleware, the membership-verified tenant
# resolver, the metering middleware, the login-time session enricher, the
# ``Require.org_*`` requirements, the organization tables and roles, the
# ``/api/orgs/`` routes and the organization admin views.
orgs = install_organizations(
    app,
    policy=POLICY,
    plans=PLANS,
    api_key_model=OrgAPIKey,
    meter_engine=meter_engine,
    admin=admin,
    routes_prefix="/api",
)

# Inside BOTH identity establishers — SessionAuth and the OrgAPIKeyAuth the
# installation adds — so the limiter's key function can name whichever caller
# arrived, rather than collapsing every machine client into one IP bucket.
app.use(
    RateLimitMiddleware(
        max_requests=CONFIG.rate_limit_requests,
        window_seconds=CONFIG.rate_limit_window_seconds,
    )
)


# No catch-all exception handler: the organization layer declares accurate
# statuses for its own failures (403 for an actor who may not act, 409 for a
# request the configured shape forbids), and a handler registered for
# ``Exception`` is found first and would turn every one of them into a 500.


@app.on_startup
async def _startup():
    org_count = await Organization.objects.count()
    logger.info(
        "Multi-tenant SaaS ready: {count} organizations, membership={mode}",
        count=org_count,
        mode=POLICY.membership.value,
    )


# ---------------------------------------------------------------------------
# Guard chains — per-organization roles, no hand-rolled hierarchy
# ---------------------------------------------------------------------------

# The seeded role templates are flat, so "at least a member" is spelled as the
# set of roles that may write rather than as a rank comparison. A member with
# only the ``billing`` role reads but never writes.
WRITER_ROLES = ("owner", "admin", "member")
ADMIN_ROLES = ("owner", "admin")

# Membership is the whole requirement: it denies an anonymous caller (which
# resolves no organization at all) and a member acting outside a role, and it
# accepts an organization API key as readily as a session, so one chain covers
# human and machine callers alike.
REQUIRE_MEMBER = (Require.org_member(),)
REQUIRE_WRITER = (Require.any_of(*(Require.org_role(role) for role in WRITER_ROLES)),)
REQUIRE_ORG_ADMIN = (Require.any_of(*(Require.org_role(role) for role in ADMIN_ROLES)),)
REQUIRE_OPERATOR = (Require.superuser(),)


def _is_org_admin(request) -> bool:
    """Whether the caller holds an administrative role in this organization.

    The roles of the organization the request acts in (``request_org_roles``):
    a key principal's in its own organization, a session's in the resolved one
    — never the session's ACTIVE organization when a claim moved the request.
    """
    held = request_org_roles(request)
    return any(role in held for role in ADMIN_ROLES)


def _actor(request) -> int | None:
    """The platform account this request acts as, by id.

    The platform's derivation (``audit.actor_of``): a session request acts as
    its user; an API-key request acts as the member who minted the key, so a
    machine write is attributed to a person rather than to an anonymous
    caller. ``None`` for a key no member minted: it acts as nobody, and owns
    nothing.
    """
    return actor_of(request).id


def _may_change_comment(request, comment: Comment, actor_id: int | None) -> bool:
    """Its author, by account id, or an organization admin.

    Decided by the key, never by a name: a caller acting as nobody owns no
    comment, and a comment whose author is gone belongs to no caller.
    """
    if actor_id is not None and comment.author_id == actor_id:
        return True
    return _is_org_admin(request)


def _comment_json(comment: Comment) -> dict[str, int | str | None]:
    """A comment as the API reports it, its author's name read through the join
    ``join_related(author="author_id")`` attached."""
    author = comment.author
    return {
        "id": comment.id,
        "task_id": comment.task_id,
        "author_id": comment.author_id,
        "author": None if author is None else author.username,
        "body": comment.body,
        "created_at": str(comment.created_at),
    }


# ---------------------------------------------------------------------------
# Root
# ---------------------------------------------------------------------------


@app.get("/")
async def root(request):
    return Response.redirect("/docs/")


# ---------------------------------------------------------------------------
# Auth — the platform's account routes
# ---------------------------------------------------------------------------

# POST /auth/login, /auth/logout, /auth/password. The organization is NOT
# chosen at login: the session enricher install_organizations registered
# materializes every membership the account holds, the roles it carries in
# each and the organization the session acts in by default — so a caller can
# never authenticate "into" an organization they do not belong to. Accounts are
# provisioned by each organization's administrators, so there is no open
# registration.
mount_account_routes(app, auth=auth, allow_register=False)


@app.get("/api/me")
@guard(Require.authenticated())
async def me(request):
    """The session's account, its memberships and the active organization."""
    session = request.session
    return Response.json(
        {
            "id": request.user.id,
            "username": request.user.username,
            "org_id": session["active_org_id"],
            "orgs": session["orgs"],
            "org_roles": session["org_roles"],
        }
    )


# ---------------------------------------------------------------------------
# Projects
# ---------------------------------------------------------------------------


@app.get("/api/projects/")
@guard(*REQUIRE_MEMBER)
async def list_projects(request):
    """List the organization's projects (keyset-paginated)."""
    paginator = CursorPagination()
    paginator.page_size = 50
    paginator.ordering = "-id"

    items = await paginator.paginate_queryset(Project.objects, request)
    data = [
        {
            "id": p.id,
            "name": p.name,
            "description": p.description,
            "state": p.state,
            "created_at": str(p.created_at),
        }
        for p in items
    ]
    return paginator.get_paginated_response(data)


@app.post("/api/projects/")
@guard(*REQUIRE_WRITER)
async def create_project(request, data: ProjectIn):
    """Create a project in the caller's organization."""
    org_id = require_org_id()
    name = data.name
    project = Project(
        name=name,
        description=data.description,
        state=ProjectState.ACTIVE,
        tenant_id=org_id,
    )
    await project.save()
    await record_activity(
        "create",
        EntityRef("project", project.id),
        request=request,
        detail={"name": name},
    )
    return Response.json(
        project.to_dict(include={"id", "name", "tenant_id", "status"}), status=201
    )


@app.get("/api/projects/{id:int}")
@guard(*REQUIRE_MEMBER)
async def get_project(request, id):
    """Project detail with its task count."""
    project = await Project.objects.filter(id=id).first()
    if project is None:
        raise HTTPException(404, "Project not found")

    task_count = await Task.objects.filter(project_id=id).count()
    return Response.json(
        {
            "id": project.id,
            "name": project.name,
            "description": project.description,
            "state": project.state,
            "task_count": task_count,
            "created_at": str(project.created_at),
        }
    )


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------


@app.get("/api/tasks/")
@guard(*REQUIRE_MEMBER)
async def list_tasks(request, filters: TaskListQuery):
    """List the organization's tasks, filterable by project and state; a
    project id that is not one, or a state no task has, is the 400 naming it."""
    qs = Task.objects
    if filters.project_id is not None:
        qs = qs.filter(project_id=filters.project_id)
    if filters.state is not None:
        qs = qs.filter(state=filters.state)

    paginator = CursorPagination()
    paginator.page_size = 50
    paginator.ordering = "-id"

    items = await paginator.paginate_queryset(qs, request)
    data = [
        {
            "id": t.id,
            "project_id": t.project_id,
            "title": t.title,
            "state": t.state,
            "priority": t.priority,
            "assignee": t.assignee,
            "created_at": str(t.created_at),
        }
        for t in items
    ]
    return paginator.get_paginated_response(data)


@app.post("/api/tasks/")
@guard(*REQUIRE_WRITER)
async def create_task(request, data: TaskIn):
    """Create a task inside one of the organization's projects."""
    org_id = require_org_id()
    project_id = data.project_id
    title = data.title

    # Tenant-scoped: a project in another organization simply is not found.
    if not await Project.objects.filter(id=project_id).exists():
        raise HTTPException(404, "Project not found")

    task = Task(
        project_id=project_id,
        title=title,
        description=data.description,
        state=TaskState.TODO,
        priority=data.priority,
        assignee=data.assignee,
        tenant_id=org_id,
    )
    await task.save()
    await record_activity(
        "create",
        EntityRef("task", task.id),
        request=request,
        detail={"title": title, "project_id": project_id},
    )
    return Response.json(
        task.to_dict(include={"id", "project_id", "title", "state", "tenant_id"}),
        status=201,
    )


@app.patch("/api/tasks/{id:int}")
@guard(*REQUIRE_WRITER)
async def update_task(request, id, data: TaskPatch):
    """Update a task's state, priority, assignee, title or description."""
    org_id = require_org_id()
    task = await Task.objects.filter(id=id).first()
    if task is None:
        raise HTTPException(404, "Task not found")

    # The columns hold each enum's value; the audit trail records the same.
    changed: dict[str, str] = {
        key: value.value if isinstance(value, enum.Enum) else value
        for key, value in (
            ("title", data.title),
            ("description", data.description),
            ("state", data.state),
            ("priority", data.priority),
            ("assignee", data.assignee),
        )
        if value is not None
    }
    if not changed:
        raise HTTPException(400, "No valid fields to update")

    await Task.objects.filter(id=id).update(**changed)
    task = await Task.objects.filter(id=id).first()
    await record_activity(
        "update", EntityRef("task", id), request=request, detail=changed
    )
    return Response.json(
        {
            "id": task.id,
            "title": task.title,
            "state": task.state,
            "priority": task.priority,
            "assignee": task.assignee,
        }
    )


# ---------------------------------------------------------------------------
# Comments
# ---------------------------------------------------------------------------


@app.get("/api/tasks/{id:int}/comments/")
@guard(*REQUIRE_MEMBER)
async def list_comments(request, id):
    """List a task's comments."""
    if not await Task.objects.filter(id=id).exists():
        raise HTTPException(404, "Task not found")

    paginator = CursorPagination()
    paginator.page_size = 50
    paginator.ordering = "-id"

    items = await paginator.paginate_queryset(
        Comment.objects.join_related(author="author_id").filter(task_id=id), request
    )
    return paginator.get_paginated_response([_comment_json(c) for c in items])


@app.post("/api/tasks/{id:int}/comments/")
@guard(*REQUIRE_MEMBER)
async def create_comment(request, id, data: CommentIn):
    """Comment on a task. Any member of the organization may comment."""
    org_id = require_org_id()
    if not await Task.objects.filter(id=id).exists():
        raise HTTPException(404, "Task not found")
    body = data.body

    actor_id = _actor(request)
    comment = Comment(
        task_id=id,
        author_id=actor_id,
        body=body,
        tenant_id=org_id,
    )
    await comment.save()
    await record_activity(
        "create",
        EntityRef("comment", comment.id),
        request=request,
        detail={"task_id": id},
    )
    created = (
        await Comment.objects.join_related(author="author_id")
        .filter(id=comment.id)
        .first()
    )
    return Response.json(_comment_json(created), status=201)


@app.patch("/api/comments/{id:int}")
@guard(*REQUIRE_MEMBER)
async def update_comment(request, id, data: CommentIn):
    """Edit a comment. Its author, or an organization admin."""
    org_id = require_org_id()
    comment = (
        await Comment.objects.join_related(author="author_id").filter(id=id).first()
    )
    if comment is None:
        raise HTTPException(404, "Comment not found")
    actor_id = _actor(request)
    # The comment is already listed to every member of this organization, so
    # refusing with 403 tells the caller nothing the listing did not.
    if not _may_change_comment(request, comment, actor_id):
        raise HTTPException(403, "You can only edit your own comments")

    body = data.body
    comment.body = body
    await comment.save()
    await record_activity(
        "update", EntityRef("comment", id), request=request, detail={"body": body}
    )
    return Response.json(_comment_json(comment))


@app.delete("/api/comments/{id:int}")
@guard(*REQUIRE_MEMBER)
async def delete_comment(request, id):
    """Delete a comment. Its author, or an organization admin."""
    org_id = require_org_id()
    comment = await Comment.objects.filter(id=id).first()
    if comment is None:
        raise HTTPException(404, "Comment not found")
    actor_id = _actor(request)
    if not _may_change_comment(request, comment, actor_id):
        raise HTTPException(403, "You can only delete your own comments")

    await Comment.objects.filter(id=id).delete()
    await record_activity("delete", EntityRef("comment", id), request=request)
    return Response.json({"ok": True})


# ---------------------------------------------------------------------------
# Statistics and audit trail
# ---------------------------------------------------------------------------


@app.get("/api/stats")
@guard(*REQUIRE_MEMBER)
async def org_stats(request):
    """Per-organization usage, seats and plan."""
    org_id = require_org_id()

    projects = await Project.objects.count()
    tasks = await Task.objects.count()
    tasks_done = await Task.objects.filter(state="done").count()
    # The layer's own seat accounting: the members occupying a seat, counted
    # the way every seat check counts them.
    usage = await orgs.seat_usage(org_id)
    members = usage.used
    plan = await current_plan(org_id, PLANS, db=app.db)
    has_seat = usage.available

    return Response.json(
        {
            "org_id": org_id,
            "projects": projects,
            "tasks": tasks,
            "tasks_done": tasks_done,
            "members": members,
            "plan": plan.name,
            "seats": plan.seats,
            "seat_available": has_seat,
        }
    )


@app.get("/api/audit-log")
@guard(*REQUIRE_ORG_ADMIN)
async def audit_log(request):
    """The organization's audit trail. Owners and admins."""
    paginator = CursorPagination()
    paginator.page_size = 50
    paginator.ordering = "-id"

    items = await paginator.paginate_queryset(
        activity().join_related(actor="actor_id"), request
    )
    data = [
        {
            "id": a.id,
            "actor_id": a.actor_id,
            "actor": None if a.actor is None else a.actor.username,
            "via": a.via.value,
            "verb": a.verb,
            "target_type": a.target_type,
            # The key as it was written (an integer id stays an integer).
            "target_id": a.target.id,
            "detail": a.detail,
            "created_at": a.created_at.isoformat(),
        }
        for a in items
    ]
    return paginator.get_paginated_response(data)


# ---------------------------------------------------------------------------
# Operator routes — cross-organization, superuser only, explicitly unscoped
# ---------------------------------------------------------------------------


@app.get("/api/operator/organizations")
@guard(*REQUIRE_OPERATOR)
async def operator_list_orgs(request):
    """Every organization, with its plan."""
    orgs = await Organization.objects.order_by("id").all()
    held = await out_of_service(app.db, [org.id for org in orgs])
    result = []
    for org in orgs:
        plan = await current_plan(org.id, PLANS, db=app.db)
        result.append(
            {
                "id": org.id,
                "name": org.name,
                "slug": org.slug,
                "plan": plan.name,
                "in_service": org.id not in held,
                "created_at": str(org.created_at),
            }
        )
    return Response.json(result)


@app.get("/api/operator/stats")
@guard(*REQUIRE_OPERATOR)
async def operator_stats(request):
    """Totals across every organization.

    ``.unscoped()`` is the deliberate opt-out from tenant filtering — without
    it these queries would match nothing, because an operator belongs to no
    organization and tenant-scoped models fail closed.
    """
    return Response.json(
        {
            "total_orgs": await Organization.objects.count(),
            "total_projects": await Project.objects.unscoped().count(),
            "total_tasks": await Task.objects.unscoped().count(),
            "total_members": await Membership.objects.count(),
        }
    )


async def _set_org_suspended(
    org_id: int, suspended: bool, *, actor_id: int | None, reason: str = ""
) -> Organization:
    """Suspend or lift a suspension, through the layer's write authority.

    ``OrgService.suspend_org`` records the suspension on the organization's
    status timeline — its start, the operator, the reason, and later who lifted
    it and why — in the same transaction as one policy-generation bump, so the
    suspension reaches every member's session at once whatever their number,
    the organization's API keys stop at commit, and the change is audited in
    its trail. Whether it is in service is read from that timeline where it is
    materialized (a login, a key verification), never per request.
    """
    if not await Organization.objects.filter(id=org_id).exists():
        raise HTTPException(404, "Organization not found")
    actor = None if actor_id is None else await User.objects.filter(id=actor_id).first()
    if actor is None:
        raise HTTPException(401, "Authentication required")
    if suspended:
        return await orgs.suspend_org(actor, org_id, reason=reason)
    return await orgs.unsuspend_org(actor, org_id, reason=reason)


@app.post("/api/operator/organizations/{id:int}/suspend")
@guard(*REQUIRE_OPERATOR)
async def operator_suspend_org(request, id, data: SuspensionIn):
    """Suspend an organization, recording who did it and why."""
    actor_id = _actor(request)
    org = await _set_org_suspended(id, True, actor_id=actor_id, reason=data.reason)
    return Response.json(
        {"id": org.id, "name": org.name, "in_service": await in_service(app.db, org.id)}
    )


@app.post("/api/operator/organizations/{id:int}/unsuspend")
@guard(*REQUIRE_OPERATOR)
async def operator_unsuspend_org(request, id, data: SuspensionIn):
    """Unsuspend a suspended organization, ending its suspension event."""
    actor_id = _actor(request)
    org = await _set_org_suspended(id, False, actor_id=actor_id, reason=data.reason)
    return Response.json(
        {"id": org.id, "name": org.name, "in_service": await in_service(app.db, org.id)}
    )


@app.get("/api/operator/organizations/{id:int}/suspensions")
@guard(*REQUIRE_OPERATOR)
async def operator_suspension_history(request, id):
    """Every suspension this organization has had, newest first.

    The question a boolean cannot answer. Each entry carries when it started,
    when it ended (null while it is still in force), the operator who did it,
    and the reason they gave.
    """
    org = await Organization.objects.filter(id=id).first()
    if org is None:
        raise HTTPException(404, "Organization not found")
    history = await org.get_status_history(SUSPENSION, db=app.db)
    return Response.json(
        {
            "org_id": id,
            # The same timeline every serving decision reads — the session
            # enricher, the key middleware, the switch path — so this answer
            # and theirs cannot disagree.
            "currently_suspended": SUSPENSION in await lifecycle_statuses(app.db, id),
            "events": [
                {
                    "status": record.status,
                    "since": record.since.isoformat(),
                    "ended_at": (
                        None if record.ended_at is None else record.ended_at.isoformat()
                    ),
                    "actor_id": record.actor_id,
                    "ended_by": record.ended_by,
                    "reason": record.reason,
                    "end_reason": record.end_reason,
                }
                for record in history
            ],
        }
    )


@app.get("/api/operator/isolation-demo")
@guard(*REQUIRE_OPERATOR)
async def operator_isolation_demo(request):
    """Show that scoping, not filtering in the handler, is what isolates rows.

    ``.unscoped()`` sees every project; ``org_context(n)`` sees exactly one
    organization's, with the same query text either way.
    """
    unscoped_total = await Project.objects.unscoped().count()
    orgs = await Organization.objects.order_by("id").limit(2).all()
    per_org = {}
    for org in orgs:
        with org_context(org.id):
            per_org[org.slug] = await Project.objects.count()

    return Response.json(
        {
            "unscoped_total": unscoped_total,
            "per_org": per_org,
            "isolation_verified": sum(per_org.values()) <= unscoped_total,
        }
    )


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------

app.mount_health()


# ---------------------------------------------------------------------------
# HyperAdmin — the organization models are registered by the installer
# ---------------------------------------------------------------------------

admin.register(
    Project,
    list_display=["id", "name", "state", "tenant_id", "created_at"],
    search_fields=["name"],
    list_filter=["state"],
)

admin.register(
    Task,
    list_display=["id", "title", "state", "priority", "assignee", "project_id"],
    search_fields=["title"],
    list_filter=["state", "priority"],
    ordering="-created_at",
)

admin.register(
    Comment,
    list_display=["id", "task_id", "author_id", "created_at"],
    search_fields=["body"],
    ordering="-created_at",
)

# The platform activity trail, read-only: its one writer is record_activity.
admin.register(
    ActivityEvent,
    list_display=[
        "id",
        "tenant_id",
        "actor_id",
        "verb",
        "target_type",
        "target_id",
        "created_at",
    ],
    search_fields=["verb"],
    list_filter=["verb", "target_type"],
    ordering="-created_at",
)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=get_service("multi_tenant").port)
