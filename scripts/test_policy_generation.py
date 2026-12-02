#!/usr/bin/env python3
"""A change to the RBAC policy reaches every live session through one number.

A session freezes the authorization set it was built under — groups,
permissions, field access — so the request path costs no database work, and
something has to tell it the set moved. For a change to one user that signal
was their auth epoch. For a change to the POLICY there was none: granting a
permission to a group, revoking one, re-parenting a group or giving a group
field access wrote the row and raised nothing, so every member of the group
went on authorizing on the old set — through ``Require.permission`` and field
access — until their session ended, while ``@require_permission`` (which reads
the database) already said the opposite. The only way to reach them was to
raise each member's epoch: a write per member for a change that is one row.
The WebSocket upgrade was worse: it read the store and trusted the session
without comparing any stamp at all.

Now a policy write raises ONE aggregate counter, the policy generation, in the
same transaction as the write, and publishes it to the process after COMMIT.
Every session is stamped with (user epoch, policy generation) when it is
built, and one resolution — ``SessionAuth.resolve``, used by HTTP and by the
WebSocket upgrade, with the admin panel's gate asking the same
``stale_authorization_stamp`` question — compares both and re-materializes a
session whose stamp moved.

This proves, over a real database and real sessions:

- a permission granted to a group, a revocation, a re-parent that brings an
  ancestor's permission, a group field-access rule and an imported policy are
  each carried by a member's EXISTING session on its next request;
- the write issues the same number of statements whether the group has one
  member or forty, and raises no member's epoch;
- a policy write that rolls back raises nothing — neither the committed row
  nor the value this process adopted;
- the WebSocket upgrade and the admin gate see the change through the same
  decision;
- another process's policy write (the row raised with no local publish) is
  read back from a shared session store;
- a bulk authorization change to N users raises their epochs in ONE store
  statement;
- 24 threads resolving sessions while a change commits: no resolve that began
  after the publish serves the old set, and none fails.

# hyper-test: db_isolated
"""

import asyncio
import threading
from dataclasses import dataclass

from hyperdjango import HyperApp
from hyperdjango.admin import HyperAdmin
from hyperdjango.auth.db_sessions import DatabaseSessionStore, ensure_session_tables
from hyperdjango.auth.permissions import (
    PermissionChecker,
    get_auth_epoch,
    invalidate_users_sessions,
    policy_generation,
    read_policy_generation,
    reset_auth_epoch_authority,
    set_auth_epoch_store,
    stale_authorization_stamp,
)
from hyperdjango.auth.sessions import (
    InMemorySessionStore,
    SessionAuth,
    build_session_data,
)
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.guard import Require
from hyperdjango.guard.websocket import websocket_upgrade_guard
from hyperdjango.response import Response
from hyperdjango.testing import TestClient
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.websocket import UpgradeAdmission

DB_URL = isolated_database_url()
SECRET = "policy-generation-session-secret-0123456789"
PERM = "widget.view_widget"
THREADS = 24


@dataclass(slots=True)
class _Counter:
    """Counts the statements issued through ``db`` while installed."""

    count: int = 0

    def __call__(self, execute, sql, params):
        self.count += 1
        return execute(sql, params)


@dataclass(slots=True)
class _AdminRequest:
    """The one attribute the admin gate's rebuild reads off a request."""

    _admin_session_id: str | None = None


def build_app(auth: SessionAuth) -> HyperApp:
    app = HyperApp(title="policy-generation-fixture", debug=False)
    app.use(auth)

    @app.get("/me")
    async def me(request):
        user = request.user
        if not user.is_authenticated:
            return Response.json({"authenticated": False}, status=401)
        return {
            "has_perm": user.has_perm(PERM),
            "field_access": request.session.get("field_access", {}),
        }

    return app


async def sign_in(auth: SessionAuth, db: Database, user: User) -> str:
    """Log ``user`` in the way an application does; return the signed cookie."""
    session = await build_session_data(user.id, db, id=user.id, username=user.username)
    response = Response.json({})
    auth.login(response, session)
    cookie = response.headers["set-cookie"]
    return cookie.split(";", 1)[0].split("=", 1)[1]


def me(client: TestClient, cookie: str, name: str) -> dict[str, object]:
    return client.get("/me", headers={"cookie": f"{name}={cookie}"}).json()


async def run_tests() -> None:
    db = Database(DB_URL, max_size=THREADS + 12)
    await db.connect()
    set_db(db)
    await drop_rbac_tables(db)
    await ensure_rbac_tables(db)
    await ensure_session_tables(db)
    reset_auth_epoch_authority()

    store = InMemorySessionStore()
    auth = SessionAuth(secret=SECRET, db=db, store=store)
    app = build_app(auth)
    client = TestClient(app)
    checker = PermissionChecker(db)
    await checker.create_default_permissions("widget", "Widget")

    solo_group = await checker.create_group("solo")
    crowd_group = await checker.create_group("crowd")
    solo = await User.objects.create(
        username="solo", email="solo@example.test", password_hash="x"
    )
    await checker.add_user_to_group(solo.id, solo_group.id)
    crowd: list[User] = []
    for index in range(40):
        member = await User.objects.create(
            username=f"crowd{index}",
            email=f"crowd{index}@example.test",
            password_hash="x",
        )
        await checker.add_user_to_group(member.id, crowd_group.id)
        crowd.append(member)
    watcher = crowd[0]
    cookie = await sign_in(auth, db, watcher)
    solo_cookie = await sign_in(auth, db, solo)

    print("\n── A live session before any policy change ──")
    before = me(client, cookie, auth.cookie_name)
    check("the member signs in without the permission", before["has_perm"] is False)

    print("\n── A group grant: one write, every holder, next request ──")
    epochs_before = [get_auth_epoch(member.id) for member in crowd]
    generation_before = policy_generation()
    solo_counter = _Counter()
    with db.execute_wrapper(solo_counter):
        await checker.grant_group_perm(solo_group.id, "view_widget", "widget")
    crowd_counter = _Counter()
    with db.execute_wrapper(crowd_counter):
        await checker.grant_group_perm(crowd_group.id, "view_widget", "widget")
    check(
        "the grant issues the same statements for 40 members as for 1",
        crowd_counter.count == solo_counter.count and solo_counter.count > 0,
        f"1 member: {solo_counter.count}, 40 members: {crowd_counter.count}",
    )
    check(
        "no member's epoch was raised",
        [get_auth_epoch(member.id) for member in crowd] == epochs_before,
    )
    committed = await read_policy_generation(db)
    check(
        "the policy generation moved, and this process adopted the committed value",
        committed == generation_before + 2 and policy_generation() == committed,
        f"before={generation_before} committed={committed} "
        f"adopted={policy_generation()}",
    )
    after = me(client, cookie, auth.cookie_name)
    check(
        "the existing session carries the grant on its next request", after["has_perm"]
    )
    solo_after = me(client, solo_cookie, auth.cookie_name)
    check("so does the one-member group's", solo_after["has_perm"])

    print("\n── A revocation reaches the same session ──")
    await checker.revoke_group_perm(crowd_group.id, "view_widget", "widget")
    revoked = me(client, cookie, auth.cookie_name)
    check("the revoked permission stops working at once", revoked["has_perm"] is False)

    print("\n── A re-parent brings the ancestor's permission ──")
    parent = await checker.create_group("parent")
    await checker.grant_group_perm(parent.id, "view_widget", "widget")
    await checker.set_group_parent(crowd_group.id, parent.id)
    inherited = me(client, cookie, auth.cookie_name)
    check("the inherited permission arrives on the next request", inherited["has_perm"])

    print("\n── A group field-access rule, and a changed level ──")
    await checker.set_field_access("widget", "price", "hidden", group_id=crowd_group.id)
    hidden = me(client, cookie, auth.cookie_name)
    check(
        "the field rule is in the live session",
        hidden["field_access"].get("widget", {}).get("price") == "hidden",
        str(hidden["field_access"]),
    )
    await checker.set_field_access(
        "widget", "price", "readonly", group_id=crowd_group.id
    )
    readonly = me(client, cookie, auth.cookie_name)
    check(
        "setting the same rule again CHANGES its level",
        readonly["field_access"].get("widget", {}).get("price") == "readonly",
        str(readonly["field_access"]),
    )

    print("\n── A policy write that rolls back announces nothing ──")
    adopted = policy_generation()
    committed = await read_policy_generation(db)
    try:
        async with db.transaction():
            await checker.revoke_group_perm(parent.id, "view_widget", "widget")
            raise RuntimeError("abort")
    except RuntimeError:
        pass
    check(
        "the committed generation did not move",
        await read_policy_generation(db) == committed,
    )
    check("the adopted generation did not move", policy_generation() == adopted)
    kept = me(client, cookie, auth.cookie_name)
    check("and the session still holds the permission", kept["has_perm"])

    print("\n── The WebSocket upgrade decides through the same resolve ──")
    guard = websocket_upgrade_guard(auth, Require.permission(PERM))
    headers = {"cookie": f"{auth.cookie_name}={solo_cookie}"}
    admitted = await asyncio.to_thread(guard, "/ws", "", headers, {})
    check(
        "a holder is admitted, named as the connection's user",
        isinstance(admitted, UpgradeAdmission) and admitted.user is not None,
        str(admitted),
    )
    await checker.revoke_group_perm(solo_group.id, "view_widget", "widget")
    refused = await asyncio.to_thread(guard, "/ws", "", headers, {})
    check(
        "after a group revocation the same cookie is refused at the upgrade",
        refused == 403,
        str(refused),
    )

    print("\n── An imported policy reaches the same sessions ──")
    lacking = me(client, solo_cookie, auth.cookie_name)
    check("the solo member has lost the permission", lacking["has_perm"] is False)
    importers = {"name": "importers", "tenant_kind": None, "tenant_id": None}
    imported = await checker.import_policy(
        {
            "version": 3,
            "groups": [
                {
                    **importers,
                    "parent": None,
                    "priority": 0,
                    "rate_limit_tier": "",
                    "org_rank": None,
                }
            ],
            "user_groups": [
                {
                    "username": "solo",
                    "group": importers,
                    "tenant_kind": None,
                    "tenant_id": None,
                }
            ],
            "group_permissions": [
                {
                    "group": importers,
                    "permission": {"codename": "view_widget", "model_name": "widget"},
                    "tenant_kind": None,
                    "tenant_id": None,
                }
            ],
        }
    )
    check("the import is accepted", imported["errors"] == [], str(imported["errors"]))
    regained = me(client, solo_cookie, auth.cookie_name)
    check(
        "the existing session carries the imported grant on its next request",
        regained["has_perm"],
    )

    print("\n── The admin gate asks the same question ──")
    admin = HyperAdmin(HyperApp(title="policy-admin"), secret_key=SECRET)
    staff = await checker.ensure_group("staff")
    await checker.add_user_to_group(watcher.id, staff.id)
    admin_session = await build_session_data(watcher.id, db)
    admin_session["is_staff"] = True
    kept_same = await admin._refresh_stale_session(_AdminRequest(), admin_session)
    check("a fresh admin session is served as it is", kept_same is admin_session)
    await checker.grant_group_perm(staff.id, "view_widget", "widget")
    refreshed = await admin._refresh_stale_session(_AdminRequest(), admin_session)
    check(
        "after a policy change the admin session is re-stamped with it",
        refreshed is not None
        and refreshed.get("_policy_generation") == policy_generation(),
        str(refreshed),
    )

    print("\n── Another process's policy write, through a shared store ──")
    shared_store = DatabaseSessionStore()
    with override_setting("AUTH_EPOCH_LOCAL_TTL_SECONDS", 0):
        authority = set_auth_epoch_store(shared_store)
        check("a shared store becomes the authority", authority is not None)
        stamped = {"user_id": watcher.id}
        fresh = await stale_authorization_stamp(stamped, watcher.id)
        fresh.write(stamped)
        # Raised the way another app server raises it: the row, with no
        # publish into this process.
        await db.query_val(
            "UPDATE hyper_auth_generations SET value = value + 1 "
            "WHERE name = 'rbac' RETURNING value"
        )
        moved = await stale_authorization_stamp(stamped, watcher.id)
        check(
            "the other process's change is read back from the store",
            moved is not None and moved.generation == await read_policy_generation(db),
            str(moved),
        )

        print("\n── A bulk change to many users is one epoch write ──")
        bulk_counter = _Counter()
        with db.execute_wrapper(bulk_counter):
            await invalidate_users_sessions([member.id for member in crowd])
        check(
            "40 users' epochs are raised by one statement",
            bulk_counter.count == 1,
            str(bulk_counter.count),
        )
        rows = await db.query_val(
            "SELECT count(*) FROM hyper_auth_epochs WHERE user_id = ANY($1::bigint[])",
            [member.id for member in crowd],
        )
        check("and every one of them was raised", rows == 40, str(rows))
    reset_auth_epoch_authority()

    print("\n── 24 threads resolving while a change commits ──")
    thread_cookies = [await sign_in(auth, db, crowd[i + 1]) for i in range(THREADS)]
    await checker.revoke_group_perm(parent.id, "view_widget", "widget")
    for thread_cookie in thread_cookies:
        seen = me(client, thread_cookie, auth.cookie_name)
        if seen["has_perm"]:
            check("setup: no thread's member holds the permission yet", False)
    published = threading.Event()
    stop = threading.Event()
    stale_after_publish: list[int] = []
    failures: list[str] = []
    resolves = [0] * THREADS

    def worker(index: int) -> None:
        async def loop() -> None:
            while not stop.is_set():
                began_after = published.is_set()
                try:
                    _outcome, _sid, data = await auth.resolve(thread_cookies[index])
                # blind-except: any failure is the finding; it is recorded and
                # reported by the assertion below, never swallowed.
                except Exception as exc:
                    failures.append(repr(exc))
                    return
                holds = data is not None and PERM in data.get("permissions", [])
                if began_after:
                    resolves[index] += 1
                    if not holds:
                        stale_after_publish.append(index)
                    if resolves[index] >= 3:
                        return

        asyncio.run(loop())

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(THREADS)]
    for thread in threads:
        thread.start()
    await checker.grant_group_perm(parent.id, "view_widget", "widget")
    published.set()
    for thread in threads:
        thread.join(timeout=60)
    stop.set()
    check("no resolve failed", not failures, "; ".join(failures[:3]))
    check(
        "no resolve that began after the publish served the old set",
        not stale_after_publish,
        str(stale_after_publish[:5]),
    )
    check(
        "every thread resolved after the publish",
        all(count > 0 for count in resolves),
        str(resolves),
    )

    auth.close()
    await drop_rbac_tables(db)
    await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
