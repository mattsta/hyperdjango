"""A password change ends the account's other sessions, on every path, after COMMIT.

# hyper-test: db_isolated

What was wrong
--------------
Changing a stored password took three steps — write the new hash, end the
account's other sessions once the write has committed, record the change —
and each path kept its own subset. The admin's password field did all three
(its own ``end_sessions_for_new_password`` deferred on the save's
transaction). The password-reset confirmation wrote the hash with raw SQL and
ended nothing itself, leaning on the session auth hash, which only an
application that wired ``get_user`` ever checks. hypernews's account page
wrote the new hash with a plain ``UPDATE`` and did neither of the other two: a
session stolen before the change stayed signed in after it. ``User.set_password``
followed by ``save()`` on a stored row was a fourth path doing the first step
only.

What the fix is
---------------
``hyperdjango.auth.change_password(account, new_password, *, keep_session=,
db=, expect_hash=, via=)`` is the one verb: it validates through
``hash_chosen_password`` before anything is written, writes the hash through
``QuerySet.transition`` (conditional on ``expect_hash`` when a reset token is
bound to the old one), and defers to COMMIT the rest — the account's sessions
end through ``end_user_sessions`` (the account is a ``hyper_users`` account,
the platform's one account table, named by its ``User`` row or, for a caller
holding only the id, a ``PasswordAccount``), the changing session is re-issued under a new id carrying the new password's session hash,
and ``PASSWORD_CHANGED`` is recorded. The reset confirmation, the admin's
change writer and hypernews's account page call it; ``User.set_password``
refuses a stored row; ``tests/test_password_hash_writes.py`` refuses any other
write of the column.

What this proves, by outcome
----------------------------
A refused password changes nothing: the row keeps its hash, every session
stays, no event. A ``keep_session`` of another account is refused before the
write. A change ends the account's other sessions and keeps the changing one
under a NEW id whose cookie resolves and whose session hash is the new
password's; the row verifies the new password and not the old; one
``PASSWORD_CHANGED`` row names the account. Inside a transaction nothing is
ended before COMMIT, and a rollback ends nothing and writes nothing. A stale
``expect_hash`` writes and ends nothing. An account named by id writes the
platform row, ends its sessions in every registered store, keeps the changing
one, and judges the named subject. The reset confirmation ends the account's sessions, and its token
works once. The admin's edit form hands the validated password to the verb
and the edited user's session ends at COMMIT, not on rollback.
``User.set_password`` on a stored row is refused by name.

Measured peak RSS: 164 MB (run JSON ``peak_rss_mb``).
"""

import asyncio
import contextlib
from urllib.parse import unquote

from hyperdjango.admin import HyperAdmin
from hyperdjango.app import HyperApp
from hyperdjango.auth import (
    ChosenPassword,
    KeptSession,
    PasswordAccount,
    PasswordSubject,
    PasswordValidationError,
    SessionAuth,
    change_password,
    verify_password,
    verify_session_auth_hash,
)
from hyperdjango.auth.password_reset import (
    confirm_password_reset,
    get_token_generator,
)
from hyperdjango.auth.sessions import InMemorySessionStore
from hyperdjango.auth.user import User, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.security import (
    SecurityEvent,
    SecurityLog,
    set_security_log,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
SECRET = "pwc-session-secret-5c1e0a77"
RESET_SECRET = "pwc-reset-secret-9d4b21f3"
FIRST = "violet-harbour-lantern-47"
SECOND = "quartz-meadow-signal-83"
THIRD = "amber-orchard-compass-19"
FOURTH = "copper-tundra-beacon-62"


class Abort(Exception):
    """Raised to roll a block back."""


async def _drain() -> None:
    """Let the scheduled audit writes finish before reading them back."""
    for _ in range(20):
        await asyncio.sleep(0)


async def _changed_events(log: SecurityLog, user_id: int) -> list[dict]:
    await _drain()
    rows = await log.get_by_event(SecurityEvent.PASSWORD_CHANGED, limit=100)
    return [r for r in rows if r["user_id"] == user_id]


async def _new_user(db: Database, username: str) -> User:
    user = User(username=username, email=f"{username}@pwc.test")
    user.set_password(FIRST)
    await user.save(db=db)
    return user


async def _stored_hash(db: Database, model: type[User], pk: int) -> str:
    row = await model.objects.using(db).filter(pk=pk).first()
    return row.password_hash


def _signed_in(auth: SessionAuth, user_id: int) -> tuple[Request, Response, str]:
    data = {"id": user_id, "username": f"u{user_id}"}
    session_id = auth.store.create(dict(data))
    request = Request(
        method="POST", path="/account", session_id=session_id, session=data
    )
    return request, Response.html("ok"), session_id


def _cookie_value(auth: SessionAuth, response: Response) -> str:
    for line in response._cookie_lines():
        name, _, rest = line.partition("=")
        if name == auth.cookie_name:
            return unquote(rest.split(";", 1)[0])
    return ""


async def _refused_changes_nothing(db: Database, log: SecurityLog) -> None:
    auth = SessionAuth(secret=SECRET, store=InMemorySessionStore())
    user = await _new_user(db, "pwc-refused")
    before = await _stored_hash(db, User, user.id)
    other = auth.store.create({"id": user.id})
    try:
        await change_password(user, "password123")
        refused: list[str] = []
    except PasswordValidationError as exc:
        refused = list(exc.messages)
    check("a weak new password is refused with its reason", bool(refused), refused)
    check(
        "and the row keeps its hash",
        await _stored_hash(db, User, user.id) == before,
    )
    check("and the account's session stays", auth.store.get(other) is not None)
    check(
        "and nothing is recorded",
        await _changed_events(log, user.id) == [],
    )

    stranger = await _new_user(db, "pwc-stranger")
    request, response, _ = _signed_in(auth, stranger.id)
    try:
        await change_password(
            user, SECOND, keep_session=KeptSession(auth, request, response)
        )
        foreign = None
    except ValueError as exc:
        foreign = exc
    check(
        "a keep_session signed in as another account is refused",
        foreign is not None,
        repr(foreign),
    )
    check(
        "before the write",
        await _stored_hash(db, User, user.id) == before,
    )
    auth.close()


async def _change_keeps_one_session(db: Database, log: SecurityLog) -> None:
    auth = SessionAuth(secret=SECRET, store=InMemorySessionStore())
    user = await _new_user(db, "pwc-keeper")
    phone = auth.store.create({"id": user.id})
    laptop = auth.store.create({"id": user.id})
    request, response, current = _signed_in(auth, user.id)

    changed = await change_password(
        user, SECOND, keep_session=KeptSession(auth, request, response)
    )
    check("the change reports that it wrote", changed is True)
    stored = await _stored_hash(db, User, user.id)
    check(
        "the row verifies the new password and not the old",
        verify_password(SECOND, stored) and not verify_password(FIRST, stored),
    )
    check(
        "the caller's instance holds the stored hash",
        user.password_hash == stored,
    )
    check(
        "the account's other sessions are ended",
        auth.store.get(phone) is None and auth.store.get(laptop) is None,
    )
    check(
        "the changing session's old id stands for nothing",
        auth.store.get(current) is None,
    )
    check(
        "the changing session is kept under a new id",
        request.session_id not in (None, current)
        and auth.store.get(request.session_id) is not None,
        repr(request.session_id),
    )
    kept = auth.store.get(request.session_id) or {}
    check(
        "carrying the new password's session hash",
        verify_session_auth_hash(kept.get("_session_auth_hash", ""), stored, SECRET),
    )
    outcome, resolved, data = await auth.resolve(_cookie_value(auth, response))
    check(
        "whose cookie is on the response and resolves to it",
        outcome == "ok" and resolved == request.session_id,
        outcome,
    )
    check(
        "and the rebuild the raised epoch asks for keeps that hash, not the raw one",
        data is not None
        and verify_session_auth_hash(data.get("_session_auth_hash", ""), stored, SECRET)
        and "password_hash" not in data,
        repr(sorted(data or {})),
    )
    check(
        "and the same account",
        data is not None and data["id"] == user.id,
    )
    events = await _changed_events(log, user.id)
    check(
        "one PASSWORD_CHANGED row names the account",
        len(events) == 1 and events[0]["detail"] == "changed by the account holder",
        repr(events),
    )

    fixed = await _stored_hash(db, User, user.id)
    remaining = auth.store.create({"id": user.id})
    changed = await change_password(user, THIRD, expect_hash="not-the-stored-hash")
    check("a stale expect_hash writes nothing", changed is False)
    check(
        "and leaves the row and the sessions as they were",
        await _stored_hash(db, User, user.id) == fixed
        and auth.store.get(remaining) is not None,
    )
    auth.close()


async def _transaction_decides(db: Database) -> None:
    auth = SessionAuth(secret=SECRET, store=InMemorySessionStore())
    user = await _new_user(db, "pwc-tx")
    before = await _stored_hash(db, User, user.id)
    other = auth.store.create({"id": user.id})

    with contextlib.suppress(Abort):
        async with db.transaction():
            await change_password(PasswordAccount(user_id=user.id), SECOND)
            raise Abort
    check(
        "a change whose transaction rolls back ends no session",
        auth.store.get(other) is not None,
    )
    check(
        "and writes no hash",
        await _stored_hash(db, User, user.id) == before,
    )

    async with db.transaction():
        await change_password(PasswordAccount(user_id=user.id), SECOND)
        check(
            "a committed change ends no session before COMMIT",
            auth.store.get(other) is not None,
        )
    check("and ends it after COMMIT", auth.store.get(other) is None)
    auth.close()


async def _account_by_id(db: Database) -> None:
    auth = SessionAuth(secret=SECRET, store=InMemorySessionStore())
    user = await _new_user(db, "pwc-byid")
    other = auth.store.create({"id": user.id})
    request, response, current = _signed_in(auth, user.id)
    account = PasswordAccount(
        user_id=user.id,
        subject=PasswordSubject(username=user.username),
    )

    changed = await change_password(
        account, SECOND, keep_session=KeptSession(auth, request, response)
    )
    check("an account named by id is written", changed is True)
    check(
        "its platform row verifies the new password",
        verify_password(SECOND, await _stored_hash(db, User, user.id)),
    )
    check(
        "its other session, in a registered store, is ended",
        auth.store.get(other) is None,
    )
    check(
        "and the changing session is kept under a new id",
        request.session_id != current
        and auth.store.get(request.session_id) is not None,
    )
    try:
        await change_password(account, "pwc-byid-2024")
        similar = False
    except PasswordValidationError:
        similar = True
    check("its subject's names are judged", similar)
    auth.close()


async def _reset_confirmation(db: Database) -> None:
    auth = SessionAuth(secret=SECRET, store=InMemorySessionStore())
    user = await _new_user(db, "pwc-reset")
    other = auth.store.create({"id": user.id})
    token = get_token_generator(RESET_SECRET).make_token(user)

    ok, message = await confirm_password_reset(
        user.id, token, "password123", secret_key=RESET_SECRET
    )
    check("a reset to a weak password is refused", not ok, message)
    check("and ends no session", auth.store.get(other) is not None)

    ok, message = await confirm_password_reset(
        user.id, token, THIRD, secret_key=RESET_SECRET
    )
    check("a reset with a valid token changes the password", ok, message)
    check(
        "and the row verifies it",
        verify_password(THIRD, await _stored_hash(db, User, user.id)),
    )
    check("and ends the account's sessions", auth.store.get(other) is None)
    ok, _ = await confirm_password_reset(
        user.id, token, FOURTH, secret_key=RESET_SECRET
    )
    check("the same token does not work twice", not ok)
    auth.close()


async def _admin_edit(db: Database) -> None:
    admin = HyperAdmin(HyperApp(), prefix="/pwc-admin", require_auth=False)
    admin.register_auth_models()
    config = admin._models["users"]
    hook = config.save_hooks[0]
    store = admin._get_session_store()
    user = await _new_user(db, "pwc-admin-u")
    before = await _stored_hash(db, User, user.id)
    session_id = store.create({"id": user.id})

    edited = await hook(
        {"username": user.username, "email": user.email, "_new_password": FOURTH},
        True,
    )
    check(
        "the admin's edit hook leaves a validated ChosenPassword, not a hash column",
        isinstance(edited["_new_password"], ChosenPassword)
        and "password_hash" not in edited,
        repr(edited),
    )
    with contextlib.suppress(Abort):
        async with db.transaction():
            await config.authority_writer.change(None, user.id, dict(edited), None)
            raise Abort
    check(
        "an admin save that rolls back ends no session",
        store.get(session_id) is not None,
    )
    check(
        "and writes no hash",
        await _stored_hash(db, User, user.id) == before,
    )
    async with db.transaction():
        await config.authority_writer.change(None, user.id, dict(edited), None)
        check(
            "an admin save ends no session before COMMIT",
            store.get(session_id) is not None,
        )
    check("and ends the edited user's session after it", store.get(session_id) is None)
    check(
        "the row verifies the operator's new password",
        verify_password(FOURTH, await _stored_hash(db, User, user.id)),
    )


async def _set_password_is_for_new_accounts(db: Database) -> None:
    stored = await User.objects.using(db).filter(username="pwc-keeper").first()
    try:
        stored.set_password(FOURTH)
        refused = None
    except TypeError as exc:
        refused = exc
    check(
        "set_password on a stored row is refused, naming change_password",
        refused is not None and "change_password" in str(refused),
        repr(refused),
    )


async def main() -> bool:
    db = Database(DB_URL, max_size=8)
    await db.connect()
    set_db(db)
    log = SecurityLog(db)
    await log.ensure_table()
    set_security_log(log)
    try:
        await ensure_rbac_tables(db)
        await _refused_changes_nothing(db, log)
        await _change_keeps_one_session(db, log)
        await _transaction_decides(db)
        await _account_by_id(db)
        await _reset_confirmation(db)
        await _admin_edit(db)
        await _set_password_is_for_new_accounts(db)
    finally:
        set_security_log(None)
        set_db(None)
        await db.disconnect()
    return finish()


if __name__ == "__main__":
    run_main(lambda: asyncio.run(main()))
