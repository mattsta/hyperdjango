"""Who may see the job engine's web surfaces, and who may act on them.

The front (``services/pyjobby/app.py``) serves the admin pages, the JSON API
and the live dashboard behind the platform's sign-in (``hyper jobs web`` and
``hyper jobs ws`` serve the same parts separately, behind the same guards).
What a signed-in account -- or a platform API key, as its owner -- may do
there is the platform's RBAC, never a flag on the account: two permissions,
granted through two roles.

    jobs.view       read: every page, every ``GET /api/*``, ``/api/live``,
                    and a dashboard socket's subscriptions and watches
    jobs.operate    act: every POST, PATCH and DELETE of the admin API -- a
                    job's retry, cancel, delete, enqueue, rerun, fork, mark;
                    a queue's pause, resume, limits, clear; the dead letters;
                    schedules; a DAG's trigger, limits, backfills and a run's
                    clear, rerun, mark, cancel -- and the dashboard's cancel /
                    rerun / set_priority

    jobs_viewer     jobs.view
    jobs_operator   jobs.view + jobs.operate

A permission is ``<area>.<verb>``, the platform's form (``analytics.view``,
``book.halt``); a key's scopes are these same names.

A superuser holds both (``SessionUser.has_perm`` grants a superuser every
permission). The permissions and roles are made to exist by
:func:`ensure_roles` -- the seed calls it, and so does anything that
provisions a database for the front -- and an account gets a role through
``PermissionChecker.grant_role``; the session materialises the role's
permissions at sign-in, so every check below is a set lookup, not a query.

``GET /metrics`` is not behind either permission: it is a machine's route,
gated by the platform's scrape token (``TELEMETRY_SCRAPE_TOKEN``, presented as
``Authorization: Scrape <token>``; anything else is the unified 404, and with
no token configured it is served only with ``DEBUG`` on), because a
Prometheus scraper holds no session (:mod:`hyperdjango.jobs.web_admin`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

# Lazy: the job runtime reads the permission names below (a job class's
# web_permission) and must not pay for the RBAC machinery to start a worker;
# only ensure_roles uses it.
lazy from hyperdjango.auth.permissions import (
    GroupPermGrant,
    PermissionChecker,
    PermissionSpec,
)

#: The permission rows' ``model_name``: the namespace of the two codenames.
PERMISSION_MODEL: Final = "jobs"
VIEW_CODENAME: Final = "view"
OPERATE_CODENAME: Final = "operate"

#: The qualified names a guard asks for (``Require.permission(VIEW)``).
VIEW: Final = f"{PERMISSION_MODEL}.{VIEW_CODENAME}"
OPERATE: Final = f"{PERMISSION_MODEL}.{OPERATE_CODENAME}"

VIEWER_ROLE: Final = "jobs_viewer"
OPERATOR_ROLE: Final = "jobs_operator"


@dataclass(frozen=True, slots=True)
class AccessRoles:
    """The two roles' group ids, as :func:`ensure_roles` left them."""

    viewer: int
    operator: int


async def ensure_roles(checker: PermissionChecker) -> AccessRoles:
    """Make the job engine's two permissions and two roles exist, each role granted
    its permissions. Idempotent: a second call writes nothing and audits
    nothing (``ensure_group_perms`` grants only what is missing)."""
    permissions = await checker.ensure_permissions(
        [
            PermissionSpec(PERMISSION_MODEL, VIEW_CODENAME, "View jobs"),
            PermissionSpec(PERMISSION_MODEL, OPERATE_CODENAME, "Operate jobs"),
        ]
    )
    viewer = await checker.ensure_group(VIEWER_ROLE)
    operator = await checker.ensure_group(OPERATOR_ROLE)
    await checker.ensure_group_perms(
        [
            GroupPermGrant(viewer.id, VIEW_CODENAME, PERMISSION_MODEL),
            GroupPermGrant(operator.id, VIEW_CODENAME, PERMISSION_MODEL),
            GroupPermGrant(operator.id, OPERATE_CODENAME, PERMISSION_MODEL),
        ],
        permissions=permissions,
    )
    return AccessRoles(viewer=viewer.id, operator=operator.id)


__all__ = [
    "OPERATE",
    "OPERATE_CODENAME",
    "OPERATOR_ROLE",
    "PERMISSION_MODEL",
    "VIEW",
    "VIEWER_ROLE",
    "VIEW_CODENAME",
    "AccessRoles",
    "ensure_roles",
]
