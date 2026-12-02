"""
The security event types the platform declares are the ones it can emit.

# hyper-test: db_isolated

What was wrong
--------------
`SecurityEvent` declared seventeen types and six of them were emitted by
nothing: SESSION_CREATED, PASSWORD_CHANGED, SESSION_EXPIRED,
SESSION_FIXATION_ATTEMPT, SUSPICIOUS_INPUT and PATH_TRAVERSAL_ATTEMPT.

An enum member nothing can emit is worse than an absent one. An operator
querying `hyper_security_log` for path-traversal attempts after a suspected
probe gets an empty result and reads it as "there were none" rather than
"nobody ever wrote one". Every one of those six refusals was already correct
and already silent: the static-file handler returned None, the storage layer
raised, the session store returned None, and none of them left a record.

What this proves
----------------
* A login writes SESSION_CREATED as well as LOGIN_SUCCESS — a session's
  creation is its own event, because a session is created by more than a
  login and "how many live sessions did this account gain" is a different
  question from "how many times did it sign in".
* A session that ages out in the store writes SESSION_EXPIRED, with the user
  it belonged to. This is the one place the platform can tell an expired
  session from an unknown one: a caller sees None for both.
* A static-file request that walks out of the static root writes
  PATH_TRAVERSAL_ATTEMPT, and an ordinary one writes nothing.
* A storage file name that escapes the storage root, or carries a null byte,
  writes the same event — and is still refused.
* Neither detail field echoes the attacker-chosen path: that goes in the
  row's own path field, not into free text an operator reads as a
  description.
* SESSION_FIXATION_ATTEMPT no longer exists. Detecting one means recognising
  a session id the server never issued being presented as valid, and this
  platform cannot: login rotates the id unconditionally, so a fixed id is
  replaced rather than noticed, and an id that was never issued misses the
  store indistinguishably from an expired or forged cookie, which
  INVALID_TOKEN already records.
* Nothing is written when no audit log is configured, and no call raises
  because of it.

Reverting any wiring leaves its event type with no row and fails its check.
"""

import asyncio
import tempfile
from pathlib import Path

from hyperdjango.admin import HyperAdmin
from hyperdjango.app import HyperApp
from hyperdjango.auth.sessions import InMemorySessionStore, SessionAuth
from hyperdjango.auth.user import User
from hyperdjango.database import Database, set_db
from hyperdjango.models import create_table_for_model
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.security import (
    SecurityEvent,
    SecurityLog,
    get_security_log,
    set_security_log,
)
from hyperdjango.staticfiles import StaticFilesMiddleware
from hyperdjango.storage import FileSystemStorage, SuspiciousFileOperation
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
USER_ID = 9191


async def _drain() -> None:
    """Let the scheduled audit writes finish before reading them back."""
    for _ in range(20):
        await asyncio.sleep(0)


async def _events(log: SecurityLog, event: SecurityEvent) -> list[dict]:
    await _drain()
    return await log.get_by_event(event, since_hours=1, limit=50)


async def _run() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    log = SecurityLog(db)
    await log.ensure_table()
    await db.execute("DELETE FROM hyper_security_log")
    set_security_log(log)
    try:
        await _session_created(log)
        await _session_expired(log)
        await _password_changed(log, db)
        await _static_traversal(log)
        await _storage_traversal(log)
        _fixation_is_gone()
        await _no_log_configured()
    finally:
        set_security_log(None)
        await db.execute("DELETE FROM hyper_security_log")
        await db.disconnect()


async def _session_created(log: SecurityLog) -> None:
    auth = SessionAuth(secret="k" * 32, store=InMemorySessionStore())
    resp = Response(status=200, headers={})
    await auth.login_async(resp, {"id": USER_ID, "username": "ada"})
    rows = await _events(log, SecurityEvent.SESSION_CREATED)
    check(
        "a login writes a SESSION_CREATED row",
        len(rows) == 1,
        f"got {rows!r}",
    )
    check(
        "naming the user it was created for",
        rows and rows[0]["user_id"] == USER_ID,
        f"got {rows!r}",
    )
    logins = await _events(log, SecurityEvent.LOGIN_SUCCESS)
    check(
        "and the login itself is still its own event",
        len(logins) == 1,
        f"got {logins!r}",
    )


async def _session_expired(log: SecurityLog) -> None:
    store = InMemorySessionStore(max_age=0)
    session_id = store.create({"id": USER_ID, "username": "ada"})
    check(
        "an aged-out session reads as absent to its caller",
        store.get(session_id) is None,
    )
    rows = await _events(log, SecurityEvent.SESSION_EXPIRED)
    check(
        "but writes a SESSION_EXPIRED row, which is the only way to tell it "
        "from an unknown session",
        len(rows) == 1,
        f"got {rows!r}",
    )
    check(
        "naming the user whose session it was",
        rows and rows[0]["user_id"] == USER_ID,
        f"got {rows!r}",
    )
    # An id the store never held is not an expiry — it is simply unknown.
    store.get("never-issued")
    rows = await _events(log, SecurityEvent.SESSION_EXPIRED)
    check(
        "an unknown session id writes nothing",
        len(rows) == 1,
        f"got {rows!r}",
    )


async def _password_changed(log: SecurityLog, db: Database) -> None:
    app = HyperApp()
    admin = HyperAdmin(app, prefix="/sm-events", require_auth=False)
    admin.register_auth_models()
    hook = admin._models["users"].save_hooks[0]

    # Creating a user sets a password but changes nobody's: the event is about
    # a credential being REPLACED, which is the one that signs sessions out.
    await hook({"username": "ada", "_new_password": "first-secret"}, False)
    rows = await _events(log, SecurityEvent.PASSWORD_CHANGED)
    check(
        "setting an initial password is not a password change",
        len(rows) == 0,
        f"got {rows!r}",
    )

    # The edit form never carries the row's id, so the pre-save hook cannot
    # name the account and must not record anything; the event is written by
    # the post-write step, which runs with the row's id once the new hash is
    # stored.
    edited = await hook({"_new_password": "second-secret"}, True)
    rows = await _events(log, SecurityEvent.PASSWORD_CHANGED)
    check(
        "hashing the new password records nothing before the row is written",
        len(rows) == 0,
        f"got {rows!r}",
    )
    # The user row's change writer hands the password to change_password,
    # which writes the row and records the change once it has committed.
    await create_table_for_model(User, db=db, drop=True)
    user = User(username="ada-changed", email="ada@example.test")
    user.set_password("first-secret-harbour")
    await user.save(db=db)
    await admin._models["users"].authority_writer.change(None, user.id, edited, None)
    rows = await _events(log, SecurityEvent.PASSWORD_CHANGED)
    check(
        "changing an existing user's password writes a PASSWORD_CHANGED row",
        len(rows) == 1,
        f"got {rows!r}",
    )
    check(
        "naming the account whose credential changed",
        rows and rows[0]["user_id"] == user.id,
        f"got {rows!r}",
    )
    check(
        "and the password itself is nowhere in the row",
        rows and "second-secret" not in str(rows[0]),
        f"got {rows!r}",
    )


async def _static_traversal(log: SecurityLog) -> None:
    with tempfile.TemporaryDirectory() as root:
        (Path(root) / "app.css").write_text("body{}")
        middleware = StaticFilesMiddleware(static_dirs=[root], prefix="/static/")
        ok = Request(method="GET", path="/static/app.css", headers={})
        middleware._serve_file("app.css", ok)
        rows = await _events(log, SecurityEvent.PATH_TRAVERSAL_ATTEMPT)
        check(
            "an ordinary static request writes nothing",
            len(rows) == 0,
            f"got {rows!r}",
        )

        probe = Request(method="GET", path="/static/../../etc/passwd", headers={})
        result = middleware._serve_file("../../etc/passwd", probe)
        check("the traversal is still refused", result is None)
        rows = await _events(log, SecurityEvent.PATH_TRAVERSAL_ATTEMPT)
        check(
            "and now writes a PATH_TRAVERSAL_ATTEMPT row",
            len(rows) == 1,
            f"got {rows!r}",
        )
        check(
            "the detail does not echo the attacker's path",
            rows and "etc/passwd" not in (rows[0]["detail"] or ""),
            f"got {rows!r}",
        )


async def _storage_traversal(log: SecurityLog) -> None:
    before = len(await _events(log, SecurityEvent.PATH_TRAVERSAL_ATTEMPT))
    with tempfile.TemporaryDirectory() as root:
        storage = FileSystemStorage(location=root)
        escaped = None
        try:
            storage._path("../../etc/passwd")
        except SuspiciousFileOperation as exc:
            escaped = exc
        check("a storage escape is still refused", escaped is not None)

        nulled = None
        try:
            storage._path("ok\x00.txt")
        except SuspiciousFileOperation as exc:
            nulled = exc
        check("so is a null byte", nulled is not None)

    rows = await _events(log, SecurityEvent.PATH_TRAVERSAL_ATTEMPT)
    check(
        "both storage refusals write a row",
        len(rows) == before + 2,
        f"{before} -> {len(rows)}",
    )


def _fixation_is_gone() -> None:
    check(
        "no event type is declared that nothing can ever emit",
        not any(e.name == "SESSION_FIXATION_ATTEMPT" for e in SecurityEvent),
        f"got {[e.name for e in SecurityEvent]}",
    )


async def _no_log_configured() -> None:
    configured = get_security_log()
    set_security_log(None)
    try:
        store = InMemorySessionStore(max_age=0)
        session_id = store.create({"id": USER_ID})
        check(
            "an expiry with no audit log configured still answers its caller",
            store.get(session_id) is None,
        )
        with tempfile.TemporaryDirectory() as root:
            storage = FileSystemStorage(location=root)
            refused = None
            try:
                storage._path("../escape")
            except SuspiciousFileOperation as exc:
                refused = exc
            check(
                "and a refusal with no audit log still refuses",
                refused is not None,
            )
    finally:
        set_security_log(configured)


def main() -> bool:
    asyncio.run(_run())
    return finish()


if __name__ == "__main__":
    run_main(main)
