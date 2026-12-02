"""The workspace domain — projects, tasks and comments.

Every row belongs to an organization and to nothing else. That is the whole
data model: ``TenantMixin`` carries the ``tenant_id`` the organization resolver
sets, so no query in this service ever says "and where the organization is
mine". It cannot be forgotten, and it reads the same under both product shapes
— which is what makes one codebase run as two products.

The organization's API key is the platform's
``hyperdjango.orgs.keys.OrgAPIKey``; this service declares no key model.

Usage:
    from services.org_saas.models import Project, Task

    # Inside a request, already scoped to the caller's organization:
    project = await Project.objects.create(name="Launch")
    tasks = await Task.objects.filter(project_id=project.id).all()
"""

from typing import ClassVar

from hyperdjango.auth.user import User
from hyperdjango.enums import Enum
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.tenancy import TenantKind, TenantMixin

# The length rules of the text a member writes: each column declares its
# bound, and the request body that feeds it states the same constant.
PROJECT_NAME_MAX = 200
PROJECT_SUMMARY_MAX = 2000
TASK_TITLE_MAX = 200
COMMENT_BODY_MAX = 4000


class TaskState(Enum):
    """Where a task is in its short life."""

    TODO = "todo"
    DOING = "doing"
    DONE = "done"


class Project(TenantMixin, TimestampMixin, Model):
    """A unit of work owned by one organization."""

    class Meta:
        table = "org_saas_projects"

    # The tenant_id of every row here is an ORGANIZATION id — this service has
    # no other kind of scope. Saying so is what makes a query run under a plain
    # tenant context a refusal rather than a filter of this table by another
    # table's ids.
    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=PROJECT_NAME_MAX)
    summary: str = Field(default="", max_length=PROJECT_SUMMARY_MAX)
    created_by_user_id: int = Field(foreign_key=User, on_delete="CASCADE")


class Task(TenantMixin, TimestampMixin, Model):
    """One item inside a project."""

    class Meta:
        table = "org_saas_tasks"

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    id: int = Field(primary_key=True, auto=True)
    project_id: int = Field(foreign_key=Project, on_delete="CASCADE", index=True)
    title: str = Field(max_length=TASK_TITLE_MAX)
    state: TaskState = Field(default=TaskState.TODO)
    assignee_user_id: int | None = Field(default=None)


class Comment(TenantMixin, TimestampMixin, Model):
    """A note a member left on a task."""

    class Meta:
        table = "org_saas_comments"

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    id: int = Field(primary_key=True, auto=True)
    task_id: int = Field(foreign_key=Task, on_delete="CASCADE", index=True)
    author_user_id: int = Field(foreign_key=User, on_delete="CASCADE")
    body: str = Field(max_length=COMMENT_BODY_MAX)
