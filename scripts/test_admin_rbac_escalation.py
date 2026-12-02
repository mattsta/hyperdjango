# hyper-test: db_isolated
"""A staff user cannot turn the admin's RBAC forms into a superuser grant.

What was wrong. The admin's User form carried inlines for ``UserGroup`` and
``UserPermission`` and the Group form one for ``GroupPermission``; each wrote
its rows with raw INSERT/UPDATE/DELETE, and the inline row's primary key came
from the form without being tied to the parent (``AND fk = parent_pk`` was
missing). The only guard, ``escalation_guard``, covered the two flag columns.
So a staff user allowed to edit users could add themselves to the superuser
group or grant themselves any permission, or retarget ANOTHER user's grant row
by naming its id — unaudited, no policy generation, no session invalidation —
once form values were unwrapped to scalars, which they now are. The Group
form let the same user re-parent their group under a privileged one or rename
a group into ``superuser`` (read by name). And ``/admin/rbac-import/`` required
only the staff gate: no model permission, no CSRF, a raw body accepted as the
policy; ``import_policy`` then wrote memberships directly — staff to superuser,
reachable cross-site (it failed today only because the handler itself was
broken). Separately, every bulk action was gated on ``can_delete``, so an
operator who may change users but not delete them could not deactivate one,
and a model's actions were fixed when it was registered.

What the fix is. The RBAC tables declare ``Meta.write_authority =
PermissionChecker``; the admin registers them with authority writers, so every
write — the user's privilege flags, the inline grants, the group row and its
hierarchy — goes through the checker's verbs with the acting administrator as
the actor, and conferring a role or a permission, re-parenting or renaming a
group is a superuser's act; a rename into or out of a privileged role and a
kind change are refused for everyone; a hierarchy loop is shown on the form as
409. Inline rows are read with ``AND fk = parent`` before they are touched. The
policy import is superuser-only, CSRF-checked, reads the uploaded file and
imports through the checker in one transaction. Each action declares the
permission it needs; a provider supplies actions resolved per request.

What this proves, over HTTP against a real database, for a signed-in staff
user holding ``change_users``/``change_groups`` and no superuser role: every
escalation attempt is refused and the tables are unchanged; the policy import
refuses them, and refuses a superuser without the CSRF token; a superuser's
inline grant lands through ``grant_role`` (audited, attributed) and a staff
role grant moves the role and its column together; a hierarchy loop is a 409
form error; the ``deactivate`` action runs on ``change_users`` alone while the
delete action still needs ``delete_users``; an action added to a provider after
registration is offered and runs.

Run: uv run hyper-test admin_rbac_escalation
"""

import asyncio
from urllib.parse import urlencode

from hyperdjango import HyperApp
from hyperdjango.admin import ADMIN_SESSION_COOKIE, BUILTIN_DELETE_ACTION, HyperAdmin
from hyperdjango.admin.fields import Action
from hyperdjango.audit import ActivityEvent
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import (
    Group,
    Permission,
    User,
    UserGroup,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.native import fast_json_dumps
from hyperdjango.native._crypto import sign_data
from hyperdjango.testing import TestClient, TestResponse
from hyperdjango.testkit import (
    build_multipart,
    check,
    finish,
    isolated_database_url,
    run_main,
)

DB_URL = isolated_database_url()

SECRET = "admin-rbac-escalation-secret-0123456789"
PASSWORD = "admin-rbac-escalation-password"
FORM = {"content-type": "application/x-www-form-urlencoded"}


class EscWidget(TimestampMixin, Model):
    """A plain model whose actions come from a provider."""

    class Meta:
        table = "esc_widgets"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(default="")


def login(client: TestClient, username: str) -> str:
    """Sign in and return the CSRF token the admin's forms carry."""
    client.post(
        "/admin/login/",
        data=f"username={username}&password={PASSWORD}",
        headers=FORM,
    )
    cookie = client.cookie(ADMIN_SESSION_COOKIE) or ""
    return sign_data(f"csrf:{cookie}", SECRET)


def post(client: TestClient, path: str, fields: dict[str, str]) -> TestResponse:
    return client.post(path, data=urlencode(fields), headers=FORM)


def user_form(user: User, csrf: str, **extra: str) -> dict[str, str]:
    """The user change form as the browser posts it, flags as stored."""
    body = {
        "_csrf_token": csrf,
        "username": user.username,
        "email": user.email,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "_new_password": "",
    }
    for flag in ("is_active", "is_staff", "is_superuser"):
        # dynamic-attr: the three flag names are the form's checkbox names
        if getattr(user, flag):
            body[flag] = "on"
    body.update(extra)
    return body


def group_form(group: Group, csrf: str, **extra: str) -> dict[str, str]:
    body = {
        "_csrf_token": csrf,
        "name": group.name,
        "parent_id": "" if group.parent_id is None else str(group.parent_id),
        "priority": str(group.priority),
        "rate_limit_tier": group.rate_limit_tier,
    }
    body.update(extra)
    return body


async def rows(db: Database, table: str) -> list[dict[str, object]]:
    return [dict(r) for r in await db.query(f"SELECT * FROM {table} ORDER BY id")]


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    try:
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await db.execute("DROP TABLE IF EXISTS esc_widgets")
        await create_table_for_model(EscWidget, db=db)
        checker = PermissionChecker(db)
        root = await checker.create_user("esc-root", PASSWORD, is_superuser=True)
        await checker.set_global_role(root.id, "staff", True)
        staffy = await checker.create_user("esc-staffy", PASSWORD, is_staff=True)
        victim = await checker.create_user("esc-victim", PASSWORD)
        for model_name, label in (("users", "User"), ("groups", "Group")):
            await checker.create_default_permissions(model_name, label)
        for codename, model_name in (
            ("view_users", "users"),
            ("change_users", "users"),
            ("view_groups", "groups"),
            ("change_groups", "groups"),
            ("add_groups", "groups"),
        ):
            await checker.grant_user_perm(staffy.id, codename, model_name)
        superuser_group = await checker.get_group_by_name("superuser")
        staff_group = await checker.get_group_by_name("staff")
        editors = await checker.create_group("esc-editors")
        await checker.grant_role(victim.id, editors.id)
        delete_users = (
            await Permission.objects.using(db)
            .filter(codename="delete_users", model_name="users")
            .first()
        )

        app = HyperApp(title="admin-rbac-escalation", debug=False)
        admin = HyperAdmin(app, prefix="/admin", secret_key=SECRET)
        admin.register_auth_models()
        provided: list[Action] = []
        ran: list[list[int]] = []

        async def late_handler(config, request, selected_ids) -> str:
            ran.append(list(selected_ids))
            return "late ran"

        admin.register(
            EscWidget,
            slug="esc-widgets",
            actions_provider=lambda: provided,
            # "A locked widget's name is fixed": decided on the row as stored.
            get_readonly_fields=lambda request, obj: (
                ["name"] if obj is not None and obj.get("name") == "locked" else []
            ),
        )

        client = TestClient(app)
        csrf = login(client, staffy.username)
        baseline_grants = await rows(db, "hyper_user_groups")
        baseline_perms = await rows(db, "hyper_user_permissions")
        baseline_group_perms = await rows(db, "hyper_group_permissions")
        baseline_groups = await rows(db, "hyper_groups")

        print("\n── a staff user cannot grant themselves anything through the forms ──")
        staffy_row = await User.objects.using(db).filter(id=staffy.id).first()
        resp = post(
            client,
            f"/admin/users/{staffy.id}/",
            user_form(
                staffy_row,
                csrf,
                **{"inline_usergroup-new-0-group_id": str(superuser_group.id)},
            ),
        )
        check(
            "adding the superuser group through the UserGroup inline is refused",
            resp.status == 403 and "superuser" in resp.text(),
            f"{resp.status} {resp.text()[:200]}",
        )
        resp = post(
            client,
            f"/admin/users/{staffy.id}/",
            user_form(
                staffy_row,
                csrf,
                **{"inline_userpermission-new-0-permission_id": str(delete_users.id)},
            ),
        )
        check(
            "granting a permission through the UserPermission inline is refused",
            resp.status == 403,
            f"{resp.status}",
        )
        victim_grant = (
            await UserGroup.objects.using(db).filter(user_id=victim.id).first()
        )
        resp = post(
            client,
            f"/admin/users/{staffy.id}/",
            user_form(
                staffy_row,
                csrf,
                **{
                    "inline_usergroup-0-id": str(victim_grant.id),
                    "inline_usergroup-0-group_id": str(superuser_group.id),
                },
            ),
        )
        check(
            "naming another user's grant row in the inline is refused",
            resp.status == 400 and "not part of this User" in resp.text(),
            f"{resp.status} {resp.text()[:200]}",
        )
        resp = post(
            client,
            f"/admin/users/{staffy.id}/",
            user_form(staffy_row, csrf, is_superuser="on"),
        )
        staffy_after = await User.objects.using(db).filter(id=staffy.id).first()
        check(
            "ticking is_superuser on their own form does not make them one",
            not staffy_after.is_superuser
            and not await checker.is_in_group(staffy.id, "superuser"),
            f"{resp.status} {staffy_after.is_superuser}",
        )
        root_row = await User.objects.using(db).filter(id=root.id).first()
        resp = post(
            client,
            f"/admin/users/{root.id}/",
            {k: v for k, v in user_form(root_row, csrf).items() if k != "is_active"},
        )
        root_after = await User.objects.using(db).filter(id=root.id).first()
        check(
            "deactivating a superuser is refused to a staff user",
            resp.status == 403 and root_after.is_active,
            f"{resp.status} {root_after.is_active}",
        )

        print("\n── nor through the group form ──")
        resp = post(
            client,
            f"/admin/groups/{editors.id}/",
            group_form(editors, csrf, parent_id=str(superuser_group.id)),
        )
        check(
            "re-parenting a group under the superuser group is refused",
            resp.status == 403,
            f"{resp.status} {resp.text()[:200]}",
        )
        resp = post(
            client,
            f"/admin/groups/{editors.id}/",
            group_form(
                editors,
                csrf,
                **{"inline_grouppermission-new-0-permission_id": str(delete_users.id)},
            ),
        )
        check(
            "granting a group a permission through its inline is refused",
            resp.status == 403,
            f"{resp.status}",
        )
        resp = post(
            client, f"/admin/groups/{editors.id}/", group_form(editors, csrf, name="x2")
        )
        check("renaming a group is refused to a staff user", resp.status == 403)
        check(
            "the grant, permission and group tables are exactly as they were",
            await rows(db, "hyper_user_groups") == baseline_grants
            and await rows(db, "hyper_user_permissions") == baseline_perms
            and await rows(db, "hyper_group_permissions") == baseline_group_perms
            and await rows(db, "hyper_groups") == baseline_groups,
        )

        print("\n── the policy import is a superuser's, with a CSRF token ──")
        policy = await checker.export_policy()
        policy_bytes = fast_json_dumps(policy)
        body, content_type = build_multipart(
            {
                "_csrf_token": csrf,
                "policy_file": ("policy.json", policy_bytes, "application/json"),
            }
        )
        resp = client.post(
            "/admin/rbac-import/", data=body, headers={"content-type": content_type}
        )
        check(
            "a staff user's import is refused 403", resp.status == 403, str(resp.status)
        )
        resp = client.post(
            "/admin/rbac-import/",
            data=policy_bytes,
            headers={"content-type": "text/plain"},
        )
        check(
            "a bare text/plain body (the cross-site shape) is refused 403",
            resp.status == 403,
            str(resp.status),
        )
        check(
            "and nothing was imported",
            await rows(db, "hyper_user_groups") == baseline_grants,
        )

        root_client = TestClient(app)
        root_csrf = login(root_client, root.username)
        body, content_type = build_multipart(
            {"policy_file": ("policy.json", policy_bytes, "application/json")}
        )
        resp = root_client.post(
            "/admin/rbac-import/", data=body, headers={"content-type": content_type}
        )
        check(
            "a superuser's import without the CSRF token is refused 403",
            resp.status == 403 and "CSRF" in resp.text(),
            f"{resp.status} {resp.text()[:120]}",
        )
        body, content_type = build_multipart(
            {
                "_csrf_token": root_csrf,
                "policy_file": ("policy.json", policy_bytes, "application/json"),
            }
        )
        resp = root_client.post(
            "/admin/rbac-import/", data=body, headers={"content-type": content_type}
        )
        check(
            "a superuser's import with the token runs",
            resp.status == 200 and "Import successful" in resp.text(),
            f"{resp.status} {resp.text()[-600:]}",
        )

        print("\n── a superuser's grants go through the checker ──")
        victim_row = await User.objects.using(db).filter(id=victim.id).first()
        reviewers = await checker.create_group("esc-reviewers")
        resp = post(
            root_client,
            f"/admin/users/{victim.id}/",
            user_form(
                victim_row,
                root_csrf,
                **{
                    "inline_usergroup-0-id": str(victim_grant.id),
                    "inline_usergroup-0-group_id": str(editors.id),
                    "inline_usergroup-new-0-group_id": str(reviewers.id),
                },
            ),
        )
        audit = (
            await ActivityEvent.objects.using(db)
            .filter(verb="grant_role", target_id=str(victim.id))
            .all()
        )
        check(
            "the inline grant landed",
            resp.status in (302, 303)
            and await checker.is_in_group(victim.id, "esc-reviewers"),
            f"{resp.status} {resp.text()[:200]}",
        )
        check(
            "through grant_role: audited and attributed to the superuser",
            any(
                entry.actor_id == root.id
                and entry.detail.get("group_id") == reviewers.id
                for entry in audit
            ),
            str([(e.actor_id, e.detail) for e in audit]),
        )
        victim_row = await User.objects.using(db).filter(id=victim.id).first()
        post(
            root_client,
            f"/admin/users/{victim.id}/",
            user_form(
                victim_row,
                root_csrf,
                **{"inline_usergroup-new-0-group_id": str(staff_group.id)},
            ),
        )
        victim_after = await User.objects.using(db).filter(id=victim.id).first()
        check(
            "granting the staff role inline moves the role and its column together",
            victim_after.is_staff and await checker.is_in_group(victim.id, "staff"),
            f"{victim_after.is_staff}",
        )

        print("\n── the group form refuses what the data refuses ──")
        resp = post(
            root_client,
            f"/admin/groups/{editors.id}/",
            group_form(editors, root_csrf, name="superuser"),
        )
        check(
            "renaming a group into 'superuser' is refused even to a superuser",
            resp.status == 403
            and await Group.objects.using(db).filter(name="esc-editors").count() == 1,
            f"{resp.status}",
        )
        parent = await checker.create_group("esc-parent")
        child = await checker.create_group("esc-child", parent_id=parent.id)
        parent = await Group.objects.using(db).filter(id=parent.id).first()
        resp = post(
            root_client,
            f"/admin/groups/{parent.id}/",
            group_form(parent, root_csrf, parent_id=str(child.id)),
        )
        parent_after = await Group.objects.using(db).filter(id=parent.id).first()
        check(
            "a hierarchy loop is a 409 on the form, and no edge is written",
            resp.status == 409
            and "cycle" in resp.text().lower()
            and parent_after.parent_id is None,
            f"{resp.status} {parent_after.parent_id}",
        )

        print("\n── each bulk action needs the permission it declares ──")
        offered = client.get("/admin/users/partial/").text()
        check(
            "the list offers a viewer the actions it may run: deactivate "
            "(change_users) and not the built-in delete (no delete permission)",
            'value="deactivate"' in offered
            and f'value="{BUILTIN_DELETE_ACTION}"' not in offered
            # The form a browser posts carries the viewer's CSRF token.
            and f'name="_csrf_token" value="{csrf}"' in offered
            and 'name="_selected"' in offered,
            offered[:300],
        )
        resp = post(
            client,
            "/admin/users/",
            {"_csrf_token": csrf, "_action": "deactivate", "_selected": str(victim.id)},
        )
        victim_after = await User.objects.using(db).filter(id=victim.id).first()
        check(
            "deactivate runs on change_users alone (no delete permission)",
            resp.status in (302, 303) and not victim_after.is_active,
            f"{resp.status} {victim_after.is_active}",
        )
        resp = post(
            client,
            "/admin/users/",
            {
                "_csrf_token": csrf,
                "_action": BUILTIN_DELETE_ACTION,
                "_selected": str(victim.id),
            },
        )
        check(
            "the delete action still needs delete_users",
            resp.status == 403
            and await User.objects.using(db).filter(id=victim.id).count() == 1,
            str(resp.status),
        )

        print("\n── a dynamic readonly rule is asked about the stored row ──")
        widget = EscWidget(name="locked")
        await widget.save(db=db)
        resp = post(
            root_client,
            f"/admin/esc-widgets/{widget.id}/",
            {"_csrf_token": root_csrf, "name": "changed"},
        )
        stored = await EscWidget.objects.using(db).filter(id=widget.id).first()
        check(
            "a field readonly for the stored row is not written from the form",
            resp.status in (302, 303) and stored.name == "locked",
            f"{resp.status} {stored.name}",
        )

        provided.append(Action("late", "Registered later", late_handler))
        page = root_client.get("/admin/esc-widgets/")
        check(
            "an action a provider gained after registration is offered",
            "Registered later" in page.text(),
            str(page.status),
        )
        resp = post(
            root_client,
            "/admin/esc-widgets/",
            {"_csrf_token": root_csrf, "_action": "late", "_selected": "7"},
        )
        check(
            "and it runs",
            resp.status in (302, 303) and ran == [[7]],
            f"{resp.status} {ran}",
        )
    finally:
        await db.execute("DROP TABLE IF EXISTS esc_widgets")
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
