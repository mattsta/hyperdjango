"""
Full-Stack Task Manager — Complete Reference Scaffold.

The "start here" app for new HyperDjango developers. Demonstrates:
  - Session auth (register/login/logout)
  - 3 models with FK relationships (User, Project, Task)
  - Template inheritance (base.html → child pages)
  - Form handling with validation
  - Flash messages across redirects
  - HyperAdmin panel
  - Health/readiness probes
  - Error pages

Setup:
    uv run hyper setup --app services.full_stack.app:app --seed services.full_stack.seed:run
    uv run hyper run --app services.full_stack.app:app --port 8400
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
    mount_account_routes,
)
from hyperdjango.auth.user import User
from hyperdjango.body import read_body
from hyperdjango.conf import DEFAULTS, get_setting
from hyperdjango.context_processors import RenderContext
from hyperdjango.enums import Enum
from hyperdjango.expressions import Exists, OuterRef
from hyperdjango.guard import Require, guard
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.openapi import mount_docs
from hyperdjango.services_registry import get_service
from hyperdjango.services_runner import app_database_url
from hyperdjango.validation.core.fields import Field as VField
from hyperdjango.validation.core.validator import ValidationError, ValidationErrors
from hyperdjango.web_stack import WebProfile, use_web_stack

_APP_DIR = Path(__file__).resolve().parent

# Set per-app defaults (DEFAULTS tier — env vars still override)
DEFAULTS["DATABASE_URL"] = app_database_url("full_stack")

DATABASE_URL = get_setting("DATABASE_URL")

app = HyperApp(
    title="Task Manager",
    database=DATABASE_URL,
    templates=str(_APP_DIR / "templates"),
    debug=get_setting("DEBUG"),
)

# Middleware
auth = SessionAuth.from_settings()
use_web_stack(app, WebProfile.BROWSER, session=auth)

# Every page and write is a signed-in account's: a page sends an anonymous
# browser to sign in, a write or API call answers 401.
SIGNED_IN_PAGE = Require.authenticated(redirect_url="/login")
SIGNED_IN = Require.authenticated()

# HyperAdmin
admin = HyperAdmin(
    app,
    prefix="/admin",
    title="Task Manager Admin",
)


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class TaskState(Enum):
    TODO = "todo"
    IN_PROGRESS = "in_progress"
    DONE = "done"


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


# User model: uses framework hyper_users table + RBAC groups.
# Imported from hyperdjango.auth.user as `User` above.


class Project(TimestampMixin, Model):
    class Meta:
        table = "fs_projects"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()
    description: str = Field(default="")
    owner_id: int = Field(foreign_key=User)


class Task(TimestampMixin, Model):
    class Meta:
        table = "fs_tasks"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field()
    description: str = Field(default="")
    state: TaskState = Field(default=TaskState.TODO)
    project_id: int = Field(foreign_key=Project)
    assignee_id: int = Field(default=0)


# ---------------------------------------------------------------------------
# Validation schemas
# ---------------------------------------------------------------------------


class Registration(RegisterBody):
    """The platform's registration body, with this app's rule for a username.
    The password's only rule is the configured policy ``create_user`` runs."""

    username: str = VField(
        min_length=1, max_length=50, pattern=r"^[a-zA-Z0-9_-]+$", strip_whitespace=True
    )


class ProjectSchema(ValidatedModel):
    name: str = VField(min_length=1, max_length=200, strip_whitespace=True)
    description: str = VField(default="", max_length=2000, strip_whitespace=True)


class TaskSchema(ValidatedModel):
    title: str = VField(min_length=1, max_length=200, strip_whitespace=True)


class TaskStateSchema(ValidatedModel):
    state: TaskState


def _render(
    request, template: str, ctx: RenderContext | None = None, status: int = 200
) -> Response:
    """Render a page for this request: the platform's context processors (the
    signed-in user, the CSRF token the forms echo, flash messages) under the
    handler's own context."""
    return app.render(template, ctx, status, request=request)


# ---------------------------------------------------------------------------
# Routes: Auth
# ---------------------------------------------------------------------------


# Sign-in, registration, sign-out and password change are the platform's
# account routes rendering this app's login.html / register.html (the password
# page is the platform's default): the login lockout counted before a password
# is checked, the configured password policy as the only password rule.
mount_account_routes(
    app,
    auth=auth,
    templates=AccountTemplates(login="login.html", register="register.html"),
    json=False,
    prefix="",
    register_body=Registration,
)


# ---------------------------------------------------------------------------
# Routes: Dashboard
# ---------------------------------------------------------------------------


@app.get("/")
@guard(SIGNED_IN_PAGE)
async def dashboard(request):
    user = request.user
    projects = await Project.objects.filter(owner_id=user.id).order_by("-id").all()
    # The user's own tasks: those in a project the user owns.
    task_count = await Task.objects.filter(
        Exists(Project.objects.filter(id=OuterRef("project_id"), owner_id=user.id))
    ).count()
    return _render(
        request,
        "dashboard.html",
        {
            "user": user,
            "projects": projects,
            "task_count": task_count,
        },
    )


# ---------------------------------------------------------------------------
# Routes: Projects
# ---------------------------------------------------------------------------


@app.get("/projects/new")
@guard(SIGNED_IN_PAGE)
async def project_new(request):
    user = request.user
    return _render(request, "project_form.html", {"user": user, "error": ""})


@app.post("/projects/new")
@guard(SIGNED_IN)
async def project_create(request):
    uid = request.user.id
    try:
        data = await read_body(request, ProjectSchema)
    except (ValidationError, ValidationErrors) as exc:
        return _render(request, "project_form.html", {"error": str(exc)}, status=400)
    project = Project(name=data.name, description=data.description, owner_id=uid)
    await project.save()
    return Response.redirect(f"/projects/{project.id}")


async def _project_page(
    request, project: Project, *, error: str = "", status: int = 200
) -> Response:
    """The project page — and, with ``error`` and a 400, the answer to a form
    on it the server refused: the page the form came from, saying why."""
    tasks = await Task.objects.filter(project_id=project.id).order_by("-id").all()
    return _render(
        request,
        "project_detail.html",
        {
            "user": request.user,
            "project": project,
            "tasks": tasks,
            "states": [s.value for s in TaskState],
            "error": error,
        },
        status=status,
    )


@app.get("/projects/{id:int}")
@guard(SIGNED_IN_PAGE)
async def project_detail(request, id: int):
    project = await Project.objects.filter(id=id, owner_id=request.user.id).first()
    if not project:
        raise HTTPException(404, "Project not found")
    return await _project_page(request, project)


# ---------------------------------------------------------------------------
# Routes: Tasks
# ---------------------------------------------------------------------------


@app.post("/projects/{id:int}/tasks")
@guard(SIGNED_IN)
async def task_create(request, id: int):
    uid = request.user.id
    project = await Project.objects.filter(id=id, owner_id=uid).first()
    if not project:
        raise HTTPException(404, "Project not found")
    try:
        data = await read_body(request, TaskSchema)
    except (ValidationError, ValidationErrors) as exc:
        return await _project_page(request, project, error=str(exc), status=400)
    task = Task(title=data.title, project_id=id)
    await task.save()
    return Response.redirect(f"/projects/{id}")


async def _get_owned_task(task_id: int, user_id: int) -> Task:
    """Fetch a task and verify the user owns the parent project."""
    task = await Task.objects.filter(id=task_id).first()
    if not task:
        raise HTTPException(404, "Task not found")
    project = await Project.objects.filter(id=task.project_id, owner_id=user_id).first()
    if not project:
        raise HTTPException(404, "Task not found")
    return task


@app.post("/tasks/{id:int}/state")
@guard(SIGNED_IN)
async def task_update_state(request, id: int):
    uid = request.user.id
    task = await _get_owned_task(id, uid)
    try:
        data = await read_body(request, TaskStateSchema)
    except (ValidationError, ValidationErrors) as exc:
        project = await Project.objects.filter(id=task.project_id).first()
        return await _project_page(request, project, error=str(exc), status=400)
    await Task.objects.filter(id=id).update(state=data.state)
    return Response.redirect(f"/projects/{task.project_id}")


@app.post("/tasks/{id:int}/delete")
@guard(SIGNED_IN)
async def task_delete(request, id: int):
    uid = request.user.id
    task = await _get_owned_task(id, uid)
    project_id = task.project_id
    await Task.objects.filter(id=id).delete()
    return Response.redirect(f"/projects/{project_id}")


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


@app.get("/api/projects")
@guard(SIGNED_IN)
async def api_projects(request):
    uid = request.user.id
    projects = await Project.objects.filter(owner_id=uid).order_by("-id").all()
    return Response.json(
        {
            "projects": [
                {"id": p.id, "name": p.name, "description": p.description}
                for p in projects
            ]
        }
    )


@app.get("/api/projects/{id:int}/tasks")
@guard(SIGNED_IN)
async def api_project_tasks(request, id: int):
    uid = request.user.id
    project = await Project.objects.filter(id=id, owner_id=uid).first()
    if not project:
        raise HTTPException(404, "Project not found")
    tasks = await Task.objects.filter(project_id=id).order_by("-id").all()
    # t.status is always a TaskState enum — the field is annotated
    # `state: TaskState` and the from_record enum coercer enforces
    # it on load. No defensive isinstance guard needed.
    return Response.json(
        {
            "tasks": [
                {
                    "id": t.id,
                    "title": t.title,
                    "state": t.state.value,
                }
                for t in tasks
            ]
        }
    )


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


app.mount_health()
app.mount_version()
mount_docs(app)


# ---------------------------------------------------------------------------
# HyperAdmin registration
# ---------------------------------------------------------------------------

# User management is handled by HyperAdmin's built-in User/Group/Permission CRUD.

admin.register(
    Project,
    list_display=["id", "name", "owner_id", "created_at"],
    search_fields=["name"],
)

admin.register(
    Task,
    list_display=["id", "title", "state", "project_id", "created_at"],
    search_fields=["title"],
    list_filter=["state"],
    ordering="-created_at",
)


if __name__ == "__main__":
    _port = int(sys.argv[1]) if len(sys.argv) > 1 else get_service("full_stack").port
    app.run(port=_port)
