#!/usr/bin/env python3
# hyper-test: db_isolated
"""What the admin panel does to a live session when authorization changes.

The panel freezes an administrator's roles and resolved permissions into its
session at login, so a page costs no role query. Two mechanisms were supposed
to tell that session when the set it froze had moved, and both of them were
"sign them out".

The first is the store hook. The panel registers its session store with the
platform's session-invalidation registry, and that registry has two kinds of
entry: a hook that merely CACHES a user's authorization, called whenever the
answer changes because dropping a cache costs a recomputation, and a hook that
DESTROYS their sessions, called only by ``end_user_sessions`` — the verb for a
logout everywhere, a password change, an operator revoking access. The panel's
store deletes the user's rows, which makes it the second kind, and it was
registered as the first. So every authorization change anywhere in the
application deleted the administrator's admin sessions, and an authorization
change is usually made by somebody ELSE: an administrator handed a role while
working in the panel was thrown back to the login page by the gift.

The second is the epoch stamp, and it answered the same way. Login stamps the
auth epoch into the session and the gate compares it; a stale stamp meant delete
the session and redirect. So even with the hook corrected the outcome was
unchanged — the administrator lost the page they were in, one request later.

Both now say what they mean. The store hook is registered as session-ending, so
it fires for ``end_user_sessions`` and not for a change. The gate recomputes
instead of deleting: the roles are re-read, the staff and superuser flags
derived from them, the resolved permission set dropped so the next check
re-resolves it, and the epoch restamped. An administrator whose access GREW
sees the new access on their very next page, on the session they already had;
one who no longer holds a role that opens the panel at all is signed out, which
is what "sign in again" is for.

The checks drive the real panel over the in-process client: a staff user with
no model permission is refused the changelist, is granted a role that carries
it while signed in, and gets the page on the next request — same cookie, same
session, no login in between; then ``end_user_sessions`` ends it and the next
request is the login page; and a user whose staff role is taken away is signed
out rather than kept.

A third mechanism has to hold for any of that to work across a deployment. The
auth epoch lives in the session store when the store is one every process can
see, so that a change made by one app server reaches the sessions the others
hold — and the panel's gate has to READ it there. It read this process's
snapshot, which can only be too LOW, and too low here is not one wasted rebuild
but no rebuild: the stamp and the snapshot agree on a number a write elsewhere
has already passed, and the panel serves the privileges that write replaced. An
administrator whose only session is this panel's is exactly the case nothing
else would have refreshed the snapshot for. The gate reads through the shared
authority now, on the same terms the session middleware does.

Registering the store hook as a plain cache drop deletes the session at the
grant, and the request that should have shown the new access is a redirect to
the login page instead. Reading the snapshot instead of the shared counter
leaves a grant made by another app server invisible, and that request is the
403 it was before.

Run: uv run hyper-test admin_session_authorization
"""

import asyncio
import contextlib

from hyperdjango import HyperApp
from hyperdjango.admin import ADMIN_SESSION_COOKIE, HyperAdmin
from hyperdjango.auth import permissions as _permissions
from hyperdjango.auth.db_sessions import DatabaseSessionStore, ensure_session_tables
from hyperdjango.auth.permissions import (
    PermissionChecker,
    SharedAuthEpochs,
    end_user_sessions,
    model_perm_codename,
    model_perm_name,
    reset_auth_epoch_authority,
    set_auth_epoch_store,
    unregister_session_invalidation_hook,
)
from hyperdjango.auth.user import drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

# env-boundary: the suite-local database locator every db_isolated file
# resolves, not a framework configuration read.
DB_URL = isolated_database_url()

ADMIN_SECRET = "admin-session-authorization-secret-0123456789"
PASSWORD = "admin-session-authorization-password"
FORM_HEADERS = {"content-type": "application/x-www-form-urlencoded"}

WIDGET_SLUG = "widgets"
VIEWER_ROLE = "widget-viewers"


class Widget(TimestampMixin, Model):
    """A registered model whose changelist is permission-gated."""

    class Meta:
        table = "admin_session_authz_widgets"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=100)


# The permission the changelist asks for: named by the model, not by the slug
# the panel registers it under (auth.permissions.model_perm_name).
VIEW_PERM = model_perm_codename(Widget, "view")


def build_admin() -> tuple[HyperApp, HyperAdmin]:
    app = HyperApp(title="admin-session-authz-fixture", debug=False)
    admin = HyperAdmin(app, prefix="/admin", secret_key=ADMIN_SECRET)
    admin.register(Widget, slug=WIDGET_SLUG, list_display=["id", "name"])
    return app, admin


def sign_in(client: TestClient, username: str) -> str:
    """Sign a client in and hand back the session cookie it was issued."""
    client.post(
        "/admin/login/",
        data=f"username={username}&password={PASSWORD}",
        headers=FORM_HEADERS,
    )
    return client.cookie(ADMIN_SESSION_COOKIE) or ""


@contextlib.contextmanager
def as_other_process(authority):
    """Run the block as a DIFFERENT app server than the one serving the panel.

    Two app servers differ in exactly one thing that matters here: each holds
    its own snapshot of counters that live in the shared session store.
    Swapping the module's authority is what a second process is, from the
    code's point of view — so a grant made inside this block raises the epoch
    in the store and NOT in the panel's own snapshot, which is precisely the
    position a panel is in when the change was made somewhere else.
    """
    previous = _permissions._auth_epochs
    _permissions._auth_epochs = authority
    try:
        yield
    finally:
        _permissions._auth_epochs = previous


def changelist(client: TestClient) -> tuple[int, str]:
    """The status and Location of a request for the gated changelist."""
    response = client.get(f"/admin/{WIDGET_SLUG}/")
    location = response.headers.get("location") or response.headers.get("Location")
    return response.status, location or ""


async def check_change_from_elsewhere(db, app, checker, role_id: int) -> None:
    """The panel sees an authorization change another process made.

    Once the epoch lives in the session store, so that a change made by one app
    server reaches the sessions every other one is holding, the panel has to
    READ it there. Its gate read this process's snapshot instead — a value that
    can only be too LOW, and too low here is not one wasted rebuild but no
    rebuild at all: the stamp and the snapshot agree on a number a write
    somewhere else has already passed, and the panel goes on serving the
    privileges that write replaced. An administrator whose only session is the
    admin panel's is exactly the case nothing else would have refreshed the
    snapshot for.

    A second authority over the same rows stands in for the other app server:
    the grant is made inside it, so the store's counter moves and the panel's
    snapshot does not. The panel's very next request has to notice, with
    nothing else happening in between.
    """
    await ensure_session_tables(db=db, drop=True)
    panel_epochs = set_auth_epoch_store(DatabaseSessionStore(max_age=3600))
    check(
        "a shared session store becomes the panel's epoch authority",
        isinstance(panel_epochs, SharedAuthEpochs),
        type(panel_epochs).__name__,
    )
    if panel_epochs is None:
        return
    # Close the reuse window, so what the checks below measure is whether the
    # gate reads the shared counter at all rather than how long it may reuse
    # what it last read. The snapshot never reaches the store at any window.
    panel_epochs.local_ttl_seconds = 0.0
    elsewhere = SharedAuthEpochs(
        store=DatabaseSessionStore(max_age=3600), local_ttl_seconds=0.0
    )

    remote = await checker.create_user(
        "authz-remote",
        PASSWORD,
        email="authz-remote@example.test",
        is_staff=True,
        is_superuser=False,
    )
    client = TestClient(app)
    check("a third administrator is signed in", sign_in(client, "authz-remote") != "")
    status, _ = changelist(client)
    check(
        "and is refused the changelist they hold no permission on",
        status == 403,
        str(status),
    )

    snapshot_at_login = panel_epochs.peek(remote.id)
    with as_other_process(elsewhere):
        await checker.add_user_to_group(remote.id, role_id)
    check(
        "the panel's own snapshot never heard about the grant",
        panel_epochs.peek(remote.id) == snapshot_at_login,
        f"{panel_epochs.peek(remote.id)} vs {snapshot_at_login} at login",
    )

    status, location = changelist(client)
    check(
        "the panel's next request reads the shared epoch and notices",
        status != 403,
        f"{status} -> {location}",
    )
    check(
        "and serves the access the other app server granted",
        status == 200,
        f"{status} -> {location}",
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    app, admin = build_admin()
    try:
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await db.execute("DROP TABLE IF EXISTS admin_session_authz_widgets CASCADE")
        await create_table_for_model(Widget, db=db)
        await Widget.objects.create(name="first")

        checker = PermissionChecker(db)
        # Staff, deliberately not superuser: a superuser is given every model
        # permission unconditionally, which would hide the whole question.
        user = await checker.create_user(
            "authz-admin",
            PASSWORD,
            email="authz-admin@example.test",
            is_staff=True,
            is_superuser=False,
        )
        other = await checker.create_user(
            "authz-demoted",
            PASSWORD,
            email="authz-demoted@example.test",
            is_staff=True,
            is_superuser=False,
        )

        print("\n── An administrator signed in without the permission ──")
        client = TestClient(app)
        cookie = sign_in(client, "authz-admin")
        check("the administrator is signed in", cookie != "", repr(cookie))
        status, _ = changelist(client)
        check(
            "and is refused a model they hold no view permission on",
            status == 403,
            str(status),
        )
        sessions_before = admin._session_store.count()

        print("\n── A role granted while they work reaches the next page ──")
        await checker.create_model_permissions(Widget)
        role = await checker.create_group(VIEWER_ROLE)
        await checker.grant_group_perm(role.id, VIEW_PERM, model_perm_name(Widget))
        # The mutation that raises the epoch and fires the invalidation
        # registry. Made by somebody else, for this administrator.
        await checker.add_user_to_group(user.id, role.id)

        check(
            "the grant left the administrator's session in the store",
            admin._session_store.count() == sessions_before,
            f"{admin._session_store.count()} of {sessions_before} sessions left",
        )
        check(
            "and left the cookie they are holding untouched",
            client.cookie(ADMIN_SESSION_COOKIE) == cookie,
        )
        status, location = changelist(client)
        check(
            "the next request is still theirs, not a redirect to the login page",
            status != 302,
            f"{status} -> {location}",
        )
        check(
            "and it serves the page the role they were just given opens",
            status == 200,
            str(status),
        )

        print("\n── A role taken away closes the panel ──")
        demoted = TestClient(app)
        check(
            "a second administrator is signed in",
            sign_in(demoted, "authz-demoted") != "",
        )
        await checker.set_global_role(other.id, "staff", granted=False)
        status, location = changelist(demoted)
        check(
            "losing the staff role signs them out on their next request",
            status == 302 and "/admin/login/" in location,
            f"{status} -> {location}",
        )

        print("\n── Ending the session still ends it ──")
        await end_user_sessions(user.id)
        check(
            "the store dropped the administrator's session",
            admin._session_store.count() == 0,
            f"{admin._session_store.count()} sessions left",
        )
        status, location = changelist(client)
        check(
            "and their next request is the login page",
            status == 302 and "/admin/login/" in location,
            f"{status} -> {location}",
        )

        print("\n── A change made by another app server ──")
        await check_change_from_elsewhere(db, app, checker, role.id)
    finally:
        reset_auth_epoch_authority()
        if admin._session_store is not None:
            unregister_session_invalidation_hook(
                admin._session_store.invalidate_for_user
            )
        await db.execute("DROP TABLE IF EXISTS admin_session_authz_widgets CASCADE")
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
