#!/usr/bin/env python3
"""
End-to-end tests for the Multi-Tenant SaaS service.

The service is built on the organizational user layer, and this suite is the
proof that the layer holds every isolation guarantee the service makes:

- an organization's rows are invisible to every other organization,
- a forged or cross-organization ``X-Org-ID`` claim is refused outright,
  never quietly downgraded to the caller's own organization,
- an unauthenticated caller reads nothing at all,
- an organization API key reads its own organization and no other, and a
  forged or revoked one is rejected,
- per-organization roles decide what a member may do, and a member may hold
  different roles in different organizations,
- a suspended organization stops granting anything, and the suspension is
  recorded as a timeline event — started, ended, by whom and why — rather than
  as a boolean that remembers only the current state. The suspension is the
  layer's own operator verb (``OrgService.suspend_org``): the organization is
  out of service while the event holds, and "when was Globex suspended, by
  whom, and how many times" is answered from the same timeline.

Accounts are platform users and the account endpoints the platform's
(``mount_account_routes``): the suite proves that no table holds a password but
``hyper_users``, that a seeded account's credential is argon2id there, that a
plain member is refused the operator (superuser) routes with 403, and that a
wrong current password is a 400. Request bodies are validation models: a
missing or ill-typed field is the unified 400 before a handler runs.

A comment's author and an audit entry's actor are platform accounts by id, not
usernames: the catalog shows ``mt_comments.author_id`` and
``hyper_activity_events.actor_id`` (the platform activity trail the service
records its writes on) as ``SET NULL`` foreign keys to ``hyper_users`` and no
name column beside them; a plain member edits and deletes their own comment
(the id decides, not an admin role) while another member of the same
organization is refused both on someone else's; and the author's name in every
comment and audit response is the account's, read through the join.

Both product shapes are exercised: the default ``single`` membership mode (one
organization per account) and a ``multi`` pass where one account belongs to two
organizations, switches between them, and stays isolated after switching. The
shape comes from the service's own configuration, so each pass boots the app
with ``MULTI_TENANT_MEMBERSHIP_MODE`` set and re-seeds.

Usage:
    uv run hyper-test e2e_multi_tenant
"""

# hyper-test: e2e
# hyper-test-timeout: 600

import asyncio
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    ADMIN_PASSWORD,
    SEED_PASSWORD,
    TEST_PORTS,
    AppRunner,
    E2EResponse,
    Session,
    http_get,
    service_app,
    service_seed,
)

from hyperdjango.database import Database  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    HyperSetupError,
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.reads import (  # noqa: E402
    JSONObject,
    arr,
    field,
    nullable,
    obj,
    objs,
    strs,
)

DB_URL = isolated_database_url()
PORT = TEST_PORTS["multi_tenant"]
APP = service_app("multi_tenant")
SEED = service_seed("multi_tenant")

# Denials this suite accepts as "refused". The organization requirements answer
# 401 when the caller is known to be anonymous and 403 when the caller simply
# has no organization for this request; both are refusals, and which one a
# given route produces is the guard layer's business, not an isolation
# guarantee.
DENIED = (401, 403)


def sign_in(base: str, username: str, password: str) -> Session:
    """A session logged in as ``username``; a refused login raises naming the
    request."""
    session = Session(base_url=base)
    session.post(
        "/auth/login", body={"username": username, "password": password}
    ).expect(200)
    return session


def me_of(session: Session) -> JSONObject:
    """What the session materialized at sign-in (its memberships, active
    organization and roles), from ``/api/me``. A refusal raises naming the
    request — never an empty body every later read would take for "no
    membership"."""
    return session.get("/api/me").expect(200)


async def _identity_catalog() -> tuple[tuple[str, ...], str]:
    """The tables holding a password column, and a seeded account's hash."""
    db = Database(DB_URL)
    await db.connect()
    try:
        tables = await db.query(
            "SELECT table_name AS name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND column_name = 'password_hash' "
            "ORDER BY 1"
        )
        stored = await db.query_val(
            "SELECT password_hash FROM hyper_users WHERE username = $1",
            "acme_member",
        )
    finally:
        await db.disconnect()
    return tuple(row["name"] for row in tables), "" if stored is None else str(stored)


async def _authorship_catalog() -> dict[str, str]:
    """For each authorship column: the table its foreign key references and
    its ON DELETE action (``n`` is SET NULL), plus any name column left beside
    it."""
    db = Database(DB_URL)
    await db.connect()
    try:
        rows = await db.query(
            "SELECT con.conrelid::regclass::text || '.' || a.attname::text AS col, "
            "con.confrelid::regclass::text || ':' || con.confdeltype::text AS target "
            "FROM pg_constraint con "
            "JOIN pg_attribute a ON a.attrelid = con.conrelid "
            "AND a.attnum = con.conkey[1] "
            "WHERE con.contype = 'f' AND ("
            "(con.conrelid = to_regclass('mt_comments') AND a.attname = 'author_id') "
            "OR (con.conrelid = to_regclass('hyper_activity_events') AND a.attname = 'actor_id'))"
        )
        names = await db.query(
            "SELECT table_name || '.' || column_name AS col "
            "FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND ("
            "(table_name = 'mt_comments' AND column_name = 'author') "
            "OR (table_name = 'hyper_activity_events' AND column_name = 'username'))"
        )
    finally:
        await db.disconnect()
    found = {row["col"]: row["target"] for row in rows}
    found.update({row["col"]: "name column" for row in names})
    return found


def ids_of(response: E2EResponse) -> set[int]:
    """The ids in a cursor-paginated listing (200, ``results`` required)."""
    return {field(row, "id", int) for row in objs(response.expect(200), "results")}


# ── Shared guarantees, asserted in both membership modes ──────────────────


def run_common(base: str, mode: str) -> dict[str, int]:
    """Every guarantee that holds regardless of the membership mode.

    Returns the slug → organization id map, which the multi-membership pass
    reuses.
    """
    print(f"\n--- [{mode}] health and operator view ---")
    response = http_get(f"{base}/health")
    check(f"[{mode}] health", response.status == 200, str(response.status))

    operator = sign_in(base, "admin", ADMIN_PASSWORD)
    response = operator.get("/api/operator/organizations")
    org_rows = objs(response.expect_list(200))
    check(
        f"[{mode}] operator lists every organization",
        len(org_rows) == 3,
        f"{response.status} {response.body[:200]}",
    )
    orgs = {field(row, "slug", str): field(row, "id", int) for row in org_rows}
    check(
        f"[{mode}] plans are bound per organization",
        {field(row, "slug", str): field(row, "plan", str) for row in org_rows}
        == {"acme": "pro", "globex": "enterprise", "initech": "free"},
        response.body[:200],
    )

    response = http_get(f"{base}/api/operator/stats")
    check(
        f"[{mode}] the operator view refuses an anonymous caller",
        response.status in DENIED,
        str(response.status),
    )

    response = operator.get("/api/operator/isolation-demo")
    check(
        f"[{mode}] unscoped reads exceed any one organization's",
        response.status == 200
        and field(response.expect(200), "isolation_verified", bool) is True,
        f"{response.status} {response.body[:200]}",
    )

    # ── Sessions ─────────────────────────────────────────────────────────
    print(f"\n--- [{mode}] sessions ---")
    acme = sign_in(base, "acme_admin", SEED_PASSWORD)
    payload = me_of(acme)
    check(
        f"[{mode}] login materializes the caller's own organization",
        nullable(payload, "org_id", int) == orgs["acme"],
        str(payload),
    )
    check(
        f"[{mode}] login materializes the role held there",
        strs(payload, "org_roles") == ["owner"],
        str(payload),
    )
    globex = sign_in(base, "globex_admin", SEED_PASSWORD)
    globex_payload = me_of(globex)
    check(
        f"[{mode}] a second organization's owner logs into their own",
        nullable(globex_payload, "org_id", int) == orgs["globex"],
        str(globex_payload),
    )
    member = sign_in(base, "acme_member", SEED_PASSWORD)
    member_payload = me_of(member)
    billing = sign_in(base, "acme_billing", SEED_PASSWORD)

    # ── Platform accounts ────────────────────────────────────────────────
    print(f"\n--- [{mode}] platform accounts ---")
    tables, stored = asyncio.run(_identity_catalog())
    check(
        f"[{mode}] no password column outside hyper_users",
        tables == ("hyper_users",),
        str(tables),
    )
    check(
        f"[{mode}] a seeded account is an argon2id hyper_users row",
        stored.startswith("$argon2id$"),
        stored[:20],
    )
    authorship = asyncio.run(_authorship_catalog())
    check(
        f"[{mode}] a comment's author and an audit actor are SET NULL keys to "
        "hyper_users, with no name column beside them",
        authorship
        == {
            "mt_comments.author_id": "hyper_users:n",
            "hyper_activity_events.actor_id": "hyper_users:n",
        },
        str(authorship),
    )
    response = acme.get("/api/operator/stats")
    check(
        f"[{mode}] an organization owner's plain session is refused the operator view",
        response.status == 403,
        str(response.status),
    )
    response = member.post(
        "/auth/password",
        body={"current_password": "not-the-password", "new_password": "x" * 20},
    )
    check(
        f"[{mode}] a wrong current password is a 400 naming the field",
        response.status == 400
        and bool(strs(response.object(), "errors.current_password")),
        f"{response.status} {response.body[:200]}",
    )
    response = Session(base_url=base).post(
        "/auth/register", body={"username": "walk_in", "password": SEED_PASSWORD}
    )
    check(
        f"[{mode}] there is no open registration",
        response.status in (404, 405),
        str(response.status),
    )

    response = operator.get("/api/operator/stats")
    check(f"[{mode}] operator stats", response.status == 200, str(response.status))
    response = acme.get("/api/operator/stats")
    check(
        f"[{mode}] an organization member is not an operator",
        response.status in DENIED,
        str(response.status),
    )

    # ── Unauthenticated and forged claims ────────────────────────────────
    print(f"\n--- [{mode}] unauthenticated and forged claims ---")
    for path in ("/api/projects/", "/api/tasks/", "/api/stats", "/api/audit-log"):
        response = http_get(f"{base}{path}")
        check(
            f"[{mode}] anonymous {path} refused",
            response.status in DENIED,
            str(response.status),
        )
        response = http_get(f"{base}{path}", headers={"X-Org-ID": "acme"})
        check(
            f"[{mode}] anonymous {path} with a claimed organization refused",
            response.status in DENIED,
            str(response.status),
        )

    for path in ("/api/projects/", "/api/tasks/", "/api/stats"):
        response = acme.get(path, headers={"X-Org-ID": "globex"})
        check(
            f"[{mode}] acme claiming globex on {path} refused",
            response.status == 403,
            str(response.status),
        )
    response = acme.get("/api/projects/", headers={"X-Org-ID": "no-such-org"})
    check(
        f"[{mode}] a claim on an organization that does not exist is refused",
        response.status == 403,
        str(response.status),
    )
    response = acme.get("/api/projects/", headers={"X-Org-ID": str(orgs["globex"])})
    check(
        f"[{mode}] the same claim by numeric id is refused too",
        response.status == 403,
        str(response.status),
    )
    response = acme.get("/api/projects/", headers={"X-Org-ID": "acme"})
    check(
        f"[{mode}] claiming one's own organization is served",
        response.status == 200,
        str(response.status),
    )

    # ── Isolation ────────────────────────────────────────────────────────
    print(f"\n--- [{mode}] isolation ---")
    acme_projects = acme.get("/api/projects/")
    globex_projects = globex.get("/api/projects/")
    check(
        f"[{mode}] both organizations have projects",
        acme_projects.status == 200
        and globex_projects.status == 200
        and ids_of(acme_projects)
        and ids_of(globex_projects),
        f"{acme_projects.status} {globex_projects.status}",
    )
    check(
        f"[{mode}] project listings do not overlap",
        not (ids_of(acme_projects) & ids_of(globex_projects)),
        "listings overlap",
    )
    globex_project_id = min(ids_of(globex_projects))
    response = acme.get(f"/api/projects/{globex_project_id}")
    check(
        f"[{mode}] another organization's project is not found",
        response.status == 404,
        str(response.status),
    )

    acme_tasks = acme.get("/api/tasks/")
    globex_tasks = globex.get("/api/tasks/")
    check(
        f"[{mode}] task listings do not overlap",
        acme_tasks.status == 200
        and globex_tasks.status == 200
        and ids_of(acme_tasks)
        and not (ids_of(acme_tasks) & ids_of(globex_tasks)),
        f"{acme_tasks.status} {globex_tasks.status}",
    )
    acme_task_id = max(ids_of(acme_tasks))
    # The filters are a typed query: a project id that is not one, or past the
    # project table's key, and a state no task has are the 400 naming them,
    # never a 500 from int() or the bind.
    for query, name in (
        ("project_id=abc", "project_id"),
        ("project_id=" + "9" * 30, "project_id"),
        ("state=nonsense", "state"),
    ):
        refused = acme.get(f"/api/tasks/?{query}")
        check(
            f"[{mode}] ?{query[:24]} is refused by name",
            name in obj(refused.expect(400), "errors"),
            refused.body[:200],
        )
    response = globex.get(f"/api/tasks/{acme_task_id}/comments/")
    check(
        f"[{mode}] another organization's task has no comments to read",
        response.status == 404,
        str(response.status),
    )

    stats = acme.get("/api/stats").expect(200)
    check(
        f"[{mode}] statistics report the caller's own organization",
        field(stats, "org_id", int) == orgs["acme"]
        and field(stats, "plan", str) == "pro",
        str(stats),
    )
    check(
        f"[{mode}] seats come from the plan",
        field(stats, "seats", int) == 10
        and field(stats, "seat_available", bool) is True,
        str(stats),
    )

    # ── Writes and validation ────────────────────────────────────────────
    print(f"\n--- [{mode}] writes ---")
    stamp = str(int(time.time()) % 100000)
    response = acme.post("/api/projects/", body={"name": f"E2E Project {stamp}"})
    project = response.expect(201)
    check(
        f"[{mode}] an owner creates a project in their organization",
        field(project, "tenant_id", int) == orgs["acme"],
        f"{response.status} {response.body[:200]}",
    )
    project_id = field(project, "id", int)

    response = globex.get(f"/api/projects/{project_id}")
    check(
        f"[{mode}] the new project is invisible to the other organization",
        response.status == 404,
        str(response.status),
    )

    response = acme.post(
        "/api/tasks/",
        body={
            "project_id": project_id,
            "title": f"E2E Task {stamp}",
            "priority": "high",
        },
    )
    task = response.expect(201)
    check(
        f"[{mode}] a task is created inside the organization",
        field(task, "tenant_id", int) == orgs["acme"],
        f"{response.status} {response.body[:200]}",
    )
    task_id = field(task, "id", int)

    response = globex.post(
        "/api/tasks/", body={"project_id": project_id, "title": "cross-organization"}
    )
    check(
        f"[{mode}] a task cannot be added to another organization's project",
        response.status == 404,
        str(response.status),
    )

    response = acme.patch(f"/api/tasks/{task_id}", body={"state": "in_progress"})
    check(
        f"[{mode}] a task is updated",
        response.status == 200
        and field(response.expect(200), "state", str) == "in_progress",
        f"{response.status} {response.body[:200]}",
    )
    response = globex.patch(f"/api/tasks/{task_id}", body={"state": "done"})
    check(
        f"[{mode}] another organization cannot update that task",
        response.status == 404,
        str(response.status),
    )

    response = acme.get(f"/api/tasks/?project_id={project_id}")
    check(
        f"[{mode}] tasks filter by project",
        response.status == 200 and ids_of(response) == {task_id},
        f"{response.status} {response.body[:200]}",
    )

    response = acme.post("/api/projects/", body={})
    check(
        f"[{mode}] a project without a name is rejected",
        response.status == 400,
        str(response.status),
    )
    response = acme.post("/api/tasks/", body={})
    check(
        f"[{mode}] a task without fields is rejected",
        response.status == 400,
        str(response.status),
    )
    response = acme.patch(f"/api/tasks/{task_id}", body={"state": "nonsense"})
    check(
        f"[{mode}] an unknown task state is rejected",
        response.status == 400,
        str(response.status),
    )

    # ── Comments ─────────────────────────────────────────────────────────
    print(f"\n--- [{mode}] comments ---")
    response = acme.post(
        f"/api/tasks/{task_id}/comments/", body={"body": "First comment"}
    )
    comment = response.expect(201)
    acme_admin_id = field(payload, "id", int)
    check(
        f"[{mode}] a member comments on a task, as their account",
        nullable(comment, "author_id", int) == acme_admin_id
        and nullable(comment, "author", str) == "acme_admin",
        f"{response.status} {response.body[:200]}",
    )
    comment_id = field(comment, "id", int)
    response = member.patch(
        f"/api/comments/{comment_id}", body={"body": "Not mine to edit"}
    )
    check(
        f"[{mode}] a member cannot edit someone else's comment",
        response.status == 403,
        str(response.status),
    )
    response = member.delete(f"/api/comments/{comment_id}")
    check(
        f"[{mode}] a member cannot delete someone else's comment",
        response.status == 403,
        str(response.status),
    )
    listed = {
        field(row, "id", int): row
        for row in objs(
            member.get(f"/api/tasks/{task_id}/comments/").expect(200), "results"
        )
    }
    check(
        f"[{mode}] the refused edit and delete left the comment as it was, its "
        "author reported through the join",
        comment_id in listed
        and field(listed[comment_id], "body", str) == "First comment"
        and nullable(listed[comment_id], "author_id", int) == acme_admin_id
        and nullable(listed[comment_id], "author", str) == "acme_admin",
        str(sorted(listed)),
    )

    # A plain member holds no admin role, so what lets them change their own
    # comment is the account id alone.
    response = member.post(
        f"/api/tasks/{task_id}/comments/", body={"body": "Member's note"}
    )
    own = response.expect(201)
    acme_member_id = field(member_payload, "id", int)
    own_id = field(own, "id", int)
    check(
        f"[{mode}] a plain member's comment is attributed to their account",
        nullable(own, "author_id", int) == acme_member_id
        and nullable(own, "author", str) == "acme_member",
        f"{response.status} {response.body[:200]}",
    )
    response = billing.patch(
        f"/api/comments/{own_id}", body={"body": "Not mine either"}
    )
    check(
        f"[{mode}] another plain member of the organization cannot edit it",
        response.status == 403,
        str(response.status),
    )
    response = billing.delete(f"/api/comments/{own_id}")
    check(
        f"[{mode}] nor delete it",
        response.status == 403,
        str(response.status),
    )
    response = member.patch(
        f"/api/comments/{own_id}", body={"body": "Member's edited note"}
    )
    check(
        f"[{mode}] its author edits it without any admin role",
        response.status == 200
        and field(response.expect(200), "body", str) == "Member's edited note"
        and nullable(response.expect(200), "author", str) == "acme_member",
        f"{response.status} {response.body[:200]}",
    )
    response = member.delete(f"/api/comments/{own_id}")
    check(
        f"[{mode}] and deletes it",
        response.status == 200,
        str(response.status),
    )
    response = acme.patch(f"/api/comments/{comment_id}", body={"body": "Edited"})
    check(
        f"[{mode}] the author edits their own comment",
        response.status == 200 and field(response.expect(200), "body", str) == "Edited",
        f"{response.status} {response.body[:200]}",
    )
    response = acme.delete(f"/api/comments/{comment_id}")
    check(
        f"[{mode}] the author deletes their own comment",
        response.status == 200,
        str(response.status),
    )
    response = globex.post(
        f"/api/tasks/{task_id}/comments/", body={"body": "cross-organization"}
    )
    check(
        f"[{mode}] another organization cannot comment on that task",
        response.status == 404,
        str(response.status),
    )

    # ── Roles ────────────────────────────────────────────────────────────
    print(f"\n--- [{mode}] per-organization roles ---")
    response = billing.get("/api/projects/")
    check(
        f"[{mode}] a billing-only member reads projects",
        response.status == 200,
        str(response.status),
    )
    response = billing.post("/api/projects/", body={"name": "not allowed"})
    check(
        f"[{mode}] a billing-only member may not write",
        response.status == 403,
        str(response.status),
    )
    response = member.post("/api/projects/", body={"name": f"By member {stamp}"})
    check(
        f"[{mode}] a member may write",
        response.status == 201,
        f"{response.status} {response.body[:200]}",
    )
    response = member.get("/api/audit-log")
    check(
        f"[{mode}] a member may not read the audit trail",
        response.status == 403,
        str(response.status),
    )
    response = acme.get("/api/audit-log")
    entries = objs(response.expect(200), "results")
    check(
        f"[{mode}] an owner reads the audit trail",
        bool(entries),
        f"{response.status} {response.body[:200]}",
    )
    target_types = {field(entry, "target_type", str) for entry in entries}
    check(
        f"[{mode}] the audit trail records this organization's writes",
        target_types >= {"project", "task"},
        str(target_types),
    )
    # ``obj`` refuses a detail that is JSON text rather than an object.
    project_details = [
        obj(entry, "detail")
        for entry in entries
        if field(entry, "target_type", str) == "project"
    ]
    check(
        f"[{mode}] an entry's detail is a JSON object, not JSON text",
        bool(project_details)
        and all(field(d, "name", str) != "" for d in project_details),
        str(project_details[:2]),
    )
    vias = {field(entry, "via", str) for entry in entries}
    check(
        f"[{mode}] a session write is recorded as via=session",
        "session" in vias,
        str(vias),
    )
    comment_actors = {
        (nullable(entry, "actor_id", int), nullable(entry, "actor", str))
        for entry in entries
        if field(entry, "target_type", str) == "comment"
        and field(entry, "verb", str) == "create"
    }
    check(
        f"[{mode}] the audit trail names each actor by account, the name read "
        "through the join",
        comment_actors
        >= {
            (acme_admin_id, "acme_admin"),
            (acme_member_id, "acme_member"),
        },
        str(comment_actors),
    )

    # ── Membership routes (the framework's, not hand-rolled) ─────────────
    print(f"\n--- [{mode}] membership routes ---")
    response = acme.get("/api/orgs/")
    check(
        f"[{mode}] the caller lists only their own memberships",
        response.status == 200
        and [field(e, "slug", str) for e in objs(response.expect(200), "orgs")]
        == ["acme"],
        f"{response.status} {response.body[:200]}",
    )
    response = acme.get("/api/orgs/acme/members")
    members = objs(response.expect(200), "results")
    check(
        f"[{mode}] the organization's members are listed with their roles",
        len(members) >= 3
        and {role for row in members for role in strs(row, "roles")}
        >= {"owner", "member", "billing"},
        f"{response.status} {response.body[:300]}",
    )
    response = acme.get("/api/orgs/globex/members")
    check(
        f"[{mode}] another organization's members are not found",
        response.status == 404,
        str(response.status),
    )
    response = member.post(
        "/api/orgs/acme/members", body={"user_id": 1, "roles": ["admin"]}
    )
    check(
        f"[{mode}] a member may not add members",
        response.status == 403,
        str(response.status),
    )

    # ── Organization API keys ────────────────────────────────────────────
    print(f"\n--- [{mode}] organization API keys ---")
    response = acme.post("/api/orgs/acme/keys", body={"name": f"ci-{stamp}"})
    key = response.expect(201)
    check(
        f"[{mode}] an organization mints a key",
        field(key, "org_id", int) == orgs["acme"],
        f"{response.status} {response.body[:200]}",
    )
    raw_key = field(key, "key", str)
    key_id = field(key, "id", int)
    response = http_get(f"{base}/api/projects/", headers={"X-API-Key": raw_key})
    key_ids = ids_of(response) if response.status == 200 else set()
    check(
        f"[{mode}] the key reads its own organization",
        response.status == 200
        and bool(key_ids)
        and key_ids == ids_of(acme.get("/api/projects/")),
        f"{response.status} {response.body[:200]}",
    )
    response = http_get(
        f"{base}/api/projects/", headers={"X-API-Key": raw_key, "X-Org-ID": "globex"}
    )
    check(
        f"[{mode}] a key claiming another organization still reads only its own",
        response.status == 200
        and ids_of(response) == key_ids
        and not (key_ids & ids_of(globex_projects)),
        f"{response.status} {response.body[:200]}",
    )
    response = http_get(
        f"{base}/api/projects/", headers={"X-API-Key": "sk_org_forged-key"}
    )
    check(
        f"[{mode}] a forged key is rejected",
        response.status == 401,
        str(response.status),
    )
    response = acme.delete(f"/api/orgs/acme/keys/{key_id}")
    check(
        f"[{mode}] a key is revoked",
        response.status == 204,
        str(response.status),
    )
    response = http_get(f"{base}/api/projects/", headers={"X-API-Key": raw_key})
    check(
        f"[{mode}] a revoked key is rejected",
        response.status == 401,
        str(response.status),
    )

    # ── Suspension ───────────────────────────────────────────────────────
    print(f"\n--- [{mode}] suspension ---")
    response = operator.post(
        f"/api/operator/organizations/{orgs['globex']}/suspend",
        body={"reason": "payment failed twice"},
    )
    check(
        f"[{mode}] the operator suspends an organization",
        response.status == 200
        and field(response.expect(200), "in_service", bool) is False,
        f"{response.status} {response.body[:200]}",
    )
    response = operator.get(f"/api/operator/organizations/{orgs['globex']}/suspensions")
    history = response.expect(200)
    events = objs(history, "events")
    check(
        f"[{mode}] the suspension is on the timeline, not only in a flag",
        field(history, "currently_suspended", bool) is True,
        f"{response.status} {response.body[:200]}",
    )
    check(
        f"[{mode}] the open event names the operator and the reason they gave",
        len(events) == 1
        and nullable(events[0], "ended_at", str) is None
        and field(events[0], "reason", str) == "payment failed twice"
        and nullable(events[0], "actor_id", int) is not None,
        str(events),
    )
    suspended = sign_in(base, "globex_admin", SEED_PASSWORD)
    suspended_payload = me_of(suspended)
    check(
        f"[{mode}] a suspended organization grants no membership",
        nullable(suspended_payload, "org_id", int) is None
        and arr(suspended_payload, "orgs") == [],
        str(suspended_payload),
    )
    response = suspended.get("/api/projects/")
    check(
        f"[{mode}] a member of a suspended organization reads nothing",
        response.status in DENIED,
        str(response.status),
    )
    response = acme.get("/api/projects/")
    check(
        f"[{mode}] another organization is unaffected by the suspension",
        response.status == 200,
        str(response.status),
    )
    response = operator.post(
        f"/api/operator/organizations/{orgs['globex']}/unsuspend",
        body={"reason": "invoice settled"},
    )
    check(
        f"[{mode}] the operator unsuspends it",
        response.status == 200,
        str(response.status),
    )
    response = operator.get(f"/api/operator/organizations/{orgs['globex']}/suspensions")
    history = response.expect(200)
    events = objs(history, "events")
    check(
        f"[{mode}] the timeline closes the event rather than forgetting it",
        field(history, "currently_suspended", bool) is False
        and len(events) == 1
        and nullable(events[0], "ended_at", str) is not None
        and field(events[0], "reason", str) == "payment failed twice",
        f"{response.status} {str(events)[:300]}",
    )
    check(
        f"[{mode}] so the history still says who suspended it, and when",
        len(events) == 1
        and nullable(events[0], "actor_id", int) is not None
        and nullable(events[0], "ended_by", int) is not None,
        str(events),
    )
    restored = sign_in(base, "globex_admin", SEED_PASSWORD)
    restored_payload = me_of(restored)
    check(
        f"[{mode}] the membership is granted again",
        nullable(restored_payload, "org_id", int) == orgs["globex"]
        and restored.get("/api/projects/").status == 200,
        str(restored_payload),
    )

    # ── Admin panel ──────────────────────────────────────────────────────
    response = http_get(f"{base}/admin/login/")
    check(
        f"[{mode}] the admin panel asks for credentials",
        response.status == 200 and "username" in response.body,
        str(response.status),
    )

    return orgs


# ── Multi-membership guarantees ───────────────────────────────────────────


def run_multi(base: str, orgs: dict[str, int]) -> None:
    """One account in two organizations: claiming, switching, still isolated."""
    print("\n--- [multi] two memberships ---")
    roamer = sign_in(base, "roamer", SEED_PASSWORD)
    payload = me_of(roamer)
    memberships = objs(payload, "orgs")
    check(
        "[multi] login materializes both memberships",
        [field(entry, "slug", str) for entry in memberships] == ["acme", "globex"],
        str(payload),
    )
    check(
        "[multi] each membership carries its own roles",
        {field(entry, "slug", str): strs(entry, "roles") for entry in memberships}
        == {"acme": ["admin"], "globex": ["member"]},
        str(memberships),
    )
    check(
        "[multi] the default membership is active",
        nullable(payload, "org_id", int) == orgs["acme"],
        str(payload),
    )

    acme_rows = ids_of(roamer.get("/api/projects/"))
    globex_rows = ids_of(roamer.get("/api/projects/", headers={"X-Org-ID": "globex"}))
    check(
        "[multi] a claim on the second membership reads that organization",
        acme_rows and globex_rows and not (acme_rows & globex_rows),
        f"{sorted(acme_rows)} {sorted(globex_rows)}",
    )
    response = roamer.get("/api/audit-log")
    check(
        "[multi] the admin role in the active organization is honored",
        response.status == 200,
        str(response.status),
    )
    response = roamer.get("/api/audit-log", headers={"X-Org-ID": "globex"})
    check(
        "[multi] the member role in the claimed organization is honored",
        response.status == 403,
        str(response.status),
    )
    # The same rule inside a HANDLER, not only a guard: an admin may edit any
    # comment of the organization it administers. The roamer administers Acme
    # (the session's active organization) and is a plain member of Globex —
    # claiming Globex must not carry Acme's admin into Globex's comments.
    globex_owner = sign_in(base, "globex_admin", SEED_PASSWORD)
    globex_task = min(ids_of(globex_owner.get("/api/tasks/")))
    note = globex_owner.post(
        f"/api/tasks/{globex_task}/comments/", body={"body": "globex owner's note"}
    )
    note_id = field(note.expect(201), "id", int)
    rewritten = roamer.patch(
        f"/api/comments/{note_id}",
        body={"body": "rewritten by an acme admin"},
        headers={"X-Org-ID": "globex"},
    )
    check(
        "[multi] an Acme admin claiming Globex, where it is a member, may not "
        "edit a Globex member's comment",
        rewritten.status == 403,
        f"{rewritten.status} {rewritten.body[:200]}",
    )
    response = roamer.get("/api/projects/", headers={"X-Org-ID": "initech"})
    check(
        "[multi] an organization the account does not belong to is refused",
        response.status == 403,
        str(response.status),
    )

    print("\n--- [multi] switching ---")
    response = roamer.post("/api/orgs/globex/switch")
    check(
        "[multi] switching rebuilds the session on the second organization",
        response.status == 200
        and nullable(response.expect(200), "active_org_id", int) == orgs["globex"]
        and strs(response.expect(200), "org_roles") == ["member"],
        f"{response.status} {response.body[:200]}",
    )
    check(
        "[multi] the switched session reads the second organization",
        ids_of(roamer.get("/api/projects/")) == globex_rows,
        "rows changed after switching",
    )
    response = roamer.get("/api/audit-log")
    check(
        "[multi] roles follow the switch",
        response.status == 403,
        str(response.status),
    )
    response = roamer.get("/api/projects/", headers={"X-Org-ID": "initech"})
    check(
        "[multi] isolation still holds after switching",
        response.status == 403,
        str(response.status),
    )
    check(
        "[multi] both memberships remain visible after switching",
        [
            field(entry, "slug", str)
            for entry in objs(roamer.get("/api/orgs/").expect(200), "orgs")
        ]
        == ["acme", "globex"],
        "membership set changed",
    )
    response = roamer.post("/api/orgs/initech/switch")
    check(
        "[multi] switching into a non-membership is refused",
        response.status in (403, 404, 409),
        str(response.status),
    )


# ── Passes ────────────────────────────────────────────────────────────────


def run_pass(mode: str) -> None:
    """Seed and boot the service in one membership mode, then assert."""
    print("=" * 64)
    print(f"Multi-Tenant SaaS E2E — membership mode: {mode}")
    print("=" * 64)

    # env-boundary: building a subprocess environment, not a settings read.
    env = {"MULTI_TENANT_MEMBERSHIP_MODE": mode}
    setup_env = dict(os.environ)
    setup_env.update(env)
    try:
        hyper_setup(APP, seed=SEED, env=setup_env)
    except HyperSetupError as exc:
        check(f"[{mode}] setup and seed", False, str(exc))
        return

    with AppRunner(APP, port=PORT, readiness_path="/health", env=env) as runner:
        base = runner.url()
        orgs = run_common(base, mode)
        if mode == "multi":
            run_multi(base, orgs)


def main() -> bool:
    run_pass("single")
    run_pass("multi")
    return finish()


if __name__ == "__main__":
    run_main(main)
