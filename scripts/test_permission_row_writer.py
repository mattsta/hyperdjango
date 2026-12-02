# hyper-test: db_isolated
"""A permission renamed or deleted in the admin reaches every holder's session.

What was wrong. ``Permission`` declared no ``Meta.write_authority``, so the
admin registered it as an ordinary model and wrote its rows with generic
INSERT/UPDATE/DELETE. A permission's codename and model are what every grant
of it confers — the session's frozen permission set and ``Require.permission``
match them — so renaming ``delete_post`` to ``delete_everything``, or deleting
a permission (its grants cascade), changed what every holder may do without
raising the policy generation: every live session went on serving the old set
until it expired. Any staff user who could change permissions could do it.

What the fix is. ``Permission`` is written by the permission checker: its
``create_permission`` / ``update_permission`` / ``delete_permission`` raise
the policy generation in the same transaction when the codename or model
moves or the row goes (a display-name change grants nothing differently and
announces nothing). The admin registers ``Permission`` with those verbs as its
authority writer, a superuser's act; every generic set-based write of the
table outside the checker is refused.

What this proves: a holder's session carries the permission; renaming it
through the admin as a superuser moves the policy generation, reports the
session stale, and the rebuilt session carries the new name and not the old;
a display-name change moves nothing; a staff user is refused and the row is
unchanged; deleting it through the admin moves the generation and the rebuilt
session holds neither; a set-based delete outside the checker is refused.
"""

import asyncio
from urllib.parse import urlencode

from hyperdjango import HyperApp
from hyperdjango.admin import ADMIN_SESSION_COOKIE, HyperAdmin
from hyperdjango.auth.permissions import (
    PermissionChecker,
    policy_generation,
    stale_authorization_stamp,
)
from hyperdjango.auth.sessions import build_session_data
from hyperdjango.auth.user import Permission, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.native._crypto import sign_data
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.write_authority import WriteAuthorityError

DB_URL = isolated_database_url()

SECRET = "permission-row-writer-secret-0123456789"
PASSWORD = "permission-row-writer-password"
FORM = {"content-type": "application/x-www-form-urlencoded"}


def login(client: TestClient, username: str) -> str:
    """Sign in and return the CSRF token the admin's forms carry."""
    client.post(
        "/admin/login/",
        data=f"username={username}&password={PASSWORD}",
        headers=FORM,
    )
    cookie = client._cookies.get(ADMIN_SESSION_COOKIE, "")
    return sign_data(f"csrf:{cookie}", SECRET)


def perm_form(csrf: str, codename: str, name: str) -> str:
    return urlencode(
        {
            "_csrf_token": csrf,
            "codename": codename,
            "name": name,
            "model_name": "post",
        }
    )


async def perm_row(db: Database, perm_id: int) -> Permission | None:
    return await Permission.objects.using(db).filter(id=perm_id).first()


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    try:
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        checker = PermissionChecker(db)
        root = await checker.create_user("perm-root", PASSWORD, is_superuser=True)
        await checker.set_global_role(root.id, "staff", True)
        staffy = await checker.create_user("perm-staffy", PASSWORD, is_staff=True)
        holder = await checker.create_user("perm-holder", PASSWORD)
        await checker.create_default_permissions("permissions", "Permission")
        for codename in ("view_permissions", "change_permissions"):
            await checker.grant_user_perm(staffy.id, codename, "permissions")
        perm = await checker.create_permission("delete_post", "post", "Delete posts")
        editors = await checker.create_group("perm-editors")
        await checker.grant_group_perm(editors.id, "delete_post", "post")
        await checker.add_user_to_group(holder.id, editors.id)

        session = await build_session_data(holder.id, db, id=holder.id)
        check(
            "the holder's session carries the permission",
            "post.delete_post" in session["permissions"],
        )
        check(
            "…and is fresh",
            await stale_authorization_stamp(session, holder.id) is None,
        )

        app = HyperApp(title="permission-row-writer", debug=False)
        admin = HyperAdmin(app, prefix="/admin", secret_key=SECRET)
        admin.register_auth_models()

        print("\n── a staff user cannot rename a permission ──")
        staff_client = TestClient(app)
        staff_csrf = login(staff_client, staffy.username)
        generation = policy_generation()
        resp = staff_client.post(
            f"/admin/permissions/{perm.id}/",
            data=perm_form(staff_csrf, "delete_everything", "Delete posts"),
            headers=FORM,
        )
        stored = await perm_row(db, perm.id)
        check(
            "the staff user's rename is refused",
            resp.status == 403 and stored.codename == "delete_post",
            f"{resp.status} {stored.codename}",
        )
        check("…and nothing was announced", policy_generation() == generation)

        print("\n── a superuser's rename reaches the holder ──")
        client = TestClient(app)
        csrf = login(client, root.username)
        resp = client.post(
            f"/admin/permissions/{perm.id}/",
            data=perm_form(csrf, "delete_everything", "Delete posts"),
            headers=FORM,
        )
        stored = await perm_row(db, perm.id)
        check(
            "the rename is written",
            stored.codename == "delete_everything",
            f"{resp.status} {resp.text()[:200]}",
        )
        check("the policy generation moved", policy_generation() == generation + 1)
        check(
            "the holder's session is reported stale",
            await stale_authorization_stamp(session, holder.id) is not None,
        )
        rebuilt = await build_session_data(holder.id, db, id=holder.id)
        check(
            "the rebuilt session carries the new name and not the old",
            "post.delete_everything" in rebuilt["permissions"]
            and "post.delete_post" not in rebuilt["permissions"],
        )

        print("\n── a display-name change announces nothing ──")
        moved = policy_generation()
        client.post(
            f"/admin/permissions/{perm.id}/",
            data=perm_form(csrf, "delete_everything", "Delete anything"),
            headers=FORM,
        )
        stored = await perm_row(db, perm.id)
        check("the name is written", stored.name == "Delete anything")
        check("the policy generation did not move", policy_generation() == moved)

        print("\n── a delete reaches the holder ──")
        resp = client.post(
            f"/admin/permissions/{perm.id}/delete/",
            data=urlencode({"_csrf_token": csrf}),
            headers=FORM,
        )
        check("the permission is gone", await perm_row(db, perm.id) is None)
        check("the policy generation moved", policy_generation() == moved + 1)
        check(
            "the rebuilt session's stamp was stale",
            await stale_authorization_stamp(rebuilt, holder.id) is not None,
        )
        final = await build_session_data(holder.id, db, id=holder.id)
        check(
            "the rebuilt session holds neither name",
            not {"post.delete_everything", "post.delete_post"}
            & set(final["permissions"]),
        )

        print("\n── a set-based write outside the checker is refused ──")
        refused = False
        try:
            await Permission.objects.using(db).filter(model_name="post").delete()
        except WriteAuthorityError:
            refused = True
        check("Permission.objects…delete() raises WriteAuthorityError", refused)
    finally:
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
