# hyper-test: db_isolated
"""An account's ``is_active`` has one writer, and its change reaches every credential.

What was wrong. ``hyper_users.is_active`` (with ``is_staff``, ``is_superuser``
and ``password_hash``) is owned by a column-scoped ``Meta.write_authority``:
the set-based ORM verbs refuse it and the admin's user form hands it to
``PermissionChecker.set_active``, which audits the change and — once it
commits — raises the account's authorization epoch and drops every cached
API-key authority. Instance ``save()`` was left open for every owned column,
so ``user.is_active = False; await user.save()`` wrote the flag and announced
nothing: the account's live session went on authorizing until something else
raised its epoch, and a key middleware's cached owner authority until its
lifetime ran out. The same held for ``is_staff``/``is_superuser`` (no role
moved with the column) and ``password_hash`` (no other session ended).

What the fix is. ``User.save()`` of a STORED account refuses, naming the
writer, when it would write an owned column with a value other than the one
the row was read (or last written) with; an INSERT, and a save that leaves the
owned columns as they were, stay open. Writers that mirror their own write
onto an instance they hold (``create_user`` after granting a privileged role,
``change_password``) record it with ``User.record_authority_write`` so a later
save of that instance does not mistake the writer's change for its own.

What this proves, over HTTP against a real database: an account signed in
with a session and holding an API key, both already verified and cached with
lifetimes far longer than the test, is refused on BOTH on the very next
request after an administrator unticks "active" on the admin's user form, and
the change is in the RBAC audit log; a direct ``save()`` of a changed
``is_active`` (and of ``is_staff``, and ``update_fields=["is_active"]``) raises
``WriteAuthorityError`` naming ``set_active`` and leaves the row as it was;
an ordinary column still saves on a stored account; and an account created
staff by ``create_user``, or whose password ``change_password`` just changed,
still saves its ordinary columns through the instance the writer handed back.
"""

import asyncio
from urllib.parse import urlencode

from hyperdjango import HyperApp
from hyperdjango.admin import ADMIN_SESSION_COOKIE, HyperAdmin
from hyperdjango.audit import ActivityEvent
from hyperdjango.auth.password_change import change_password
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.signin import mount_account_routes
from hyperdjango.auth.user import (
    User,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.auth.user_api_keys import UserAPIKeyAuth, UserAPIKeyMixin
from hyperdjango.database import Database, set_db
from hyperdjango.guard import Require, guard
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.native._crypto import sign_data
from hyperdjango.response import Response
from hyperdjango.signing import SigningKey
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.write_authority import WriteAuthorityError

DB_URL = isolated_database_url()

SECRET = "is-active-single-writer-admin-secret-0123456789"
PASSWORD = "is-active-single-writer-password-7f3a"
KEY_TABLE = "is_active_single_writer_keys"
FORM = {"content-type": "application/x-www-form-urlencoded"}


class WriterKey(UserAPIKeyMixin, TimestampMixin):
    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [SigningKey(secret="is-active-single-writer-key-0123456789", version=1)]
        key_display_prefix = "sk_ia_"

    id: int = Field(primary_key=True, auto=True)


def admin_login(client: TestClient, username: str) -> str:
    """Sign in to the admin and return the CSRF token its forms carry."""
    client.post(
        "/admin/login/",
        data=f"username={username}&password={PASSWORD}",
        headers=FORM,
    )
    cookie = client._cookies.get(ADMIN_SESSION_COOKIE, "")
    return sign_data(f"csrf:{cookie}", SECRET)


async def refused(awaitable) -> str:
    """The WriteAuthorityError message the write raised, or '' when it wrote."""
    try:
        await awaitable
    except WriteAuthorityError as exc:
        return str(exc)
    return ""


async def reload(db: Database, user_id: int) -> User:
    return await User.objects.using(db).filter(id=user_id).first()


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    keys: UserAPIKeyAuth | None = None
    try:
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await create_table_for_model(WriterKey, db=db)

        checker = PermissionChecker(db)
        root = await checker.create_user("ia-root", PASSWORD, is_superuser=True)
        await checker.set_global_role(root.id, "staff", True)
        victim = await checker.create_user("ia-victim", PASSWORD)
        key = await WriterKey.generate(user_id=victim.id, name="ci")

        app = HyperApp(title="is-active-single-writer", debug=False)
        session_auth = SessionAuth(secret="is-active-single-writer-session-0123")
        app.use(session_auth)
        # Lifetimes far past the test: a refusal below is the invalidation's
        # work, never a cache running out.
        keys = UserAPIKeyAuth(
            model=WriterKey, cache_ttl_seconds=600.0, roles_ttl_seconds=600.0
        )
        app.use(keys)
        mount_account_routes(app, auth=session_auth)
        admin = HyperAdmin(app, prefix="/admin", secret_key=SECRET)
        admin.register_auth_models()

        @app.get("/who")
        @guard(Require.authenticated())
        async def who(request):
            return Response.json({"username": request.user.username})

        bearer = {"Authorization": f"Bearer {key.raw_key}"}
        human = TestClient(app)
        machine = TestClient(app)
        signed_in = human.post(
            "/auth/login", json={"username": victim.username, "password": PASSWORD}
        )
        check("the account signs in", signed_in.status == 200, signed_in.text())

        print("\n── Both credentials authorize, and are cached ──")
        for _ in range(2):
            check("the session is the account", human.get("/who").status == 200)
            check(
                "the key is the account",
                machine.get("/who", headers=bearer).status == 200,
            )

        print("\n── An administrator unticks 'active' on the user form ──")
        operator = TestClient(app)
        csrf = admin_login(operator, root.username)
        form = {
            "_csrf_token": csrf,
            "username": victim.username,
            "email": victim.email,
            "first_name": victim.first_name,
            "last_name": victim.last_name,
            "_new_password": "",
        }
        saved = operator.post(
            f"/admin/users/{victim.id}/", data=urlencode(form), headers=FORM
        )
        stored = await reload(db, victim.id)
        check(
            "the form saves and the account is inactive",
            saved.status in (302, 303) and not stored.is_active,
            f"{saved.status} {stored.is_active}",
        )
        audited = (
            await ActivityEvent.objects.using(db)
            .filter(verb="deactivate_user", target_id=str(victim.id))
            .count()
        )
        check("the deactivation is in the RBAC audit log", audited == 1, str(audited))
        after = human.get("/who")
        check(
            "the session is refused on the very next request",
            after.status == 401,
            f"{after.status} {after.text()}",
        )
        after_key = machine.get("/who", headers=bearer)
        check(
            "the API key is refused on the very next request",
            after_key.status == 401,
            f"{after_key.status} {after_key.text()}",
        )

        print("\n── A direct save of an owned column is refused by name ──")
        bystander = await checker.create_user("ia-bystander", PASSWORD)
        loaded = await reload(db, bystander.id)
        loaded.is_active = False
        message = await refused(loaded.save(db=db))
        check(
            "save() of a changed is_active raises, naming set_active",
            "set_active" in message and "is_active" in message,
            message,
        )
        check("the row is still active", (await reload(db, bystander.id)).is_active)
        loaded = await reload(db, bystander.id)
        message = await refused(loaded.save(db=db, update_fields=["is_active"]))
        check(
            "update_fields naming is_active is refused too",
            "set_active" in message,
            message,
        )
        loaded = await reload(db, bystander.id)
        loaded.is_staff = True
        message = await refused(loaded.save(db=db))
        check(
            "save() of a changed is_staff raises, naming set_global_role",
            "set_global_role" in message,
            message,
        )
        check(
            "and no staff flag was written",
            not (await reload(db, bystander.id)).is_staff,
        )

        print("\n── Ordinary columns still save ──")
        loaded = await reload(db, bystander.id)
        loaded.first_name = "Bea"
        message = await refused(loaded.save(db=db))
        check(
            "a stored account saves a changed first_name",
            message == "" and (await reload(db, bystander.id)).first_name == "Bea",
            message,
        )
        staffer = await checker.create_user("ia-staffer", PASSWORD, is_staff=True)
        staffer.last_name = "Staff"
        message = await refused(staffer.save(db=db))
        stored = await reload(db, staffer.id)
        check(
            "an account create_user made staff saves through the instance it returned",
            message == "" and stored.last_name == "Staff" and stored.is_staff,
            message,
        )
        changed = await change_password(staffer, PASSWORD + "-next", db=db)
        staffer.first_name = "Sam"
        message = await refused(staffer.save(db=db))
        stored = await reload(db, staffer.id)
        check(
            "an account change_password just changed saves its ordinary columns",
            changed
            and message == ""
            and stored.first_name == "Sam"
            and stored.password_hash == staffer.password_hash,
            message,
        )
    finally:
        if keys is not None:
            keys.close()
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> int:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
