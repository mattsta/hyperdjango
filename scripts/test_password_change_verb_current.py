"""The password-change verb proves the current password itself.

# hyper-test: db_isolated

What was wrong
--------------
``change_password`` validated the new password, wrote it and ended the
account's other sessions, but the account holder's proof — "type your current
password" — was every application's own code. Content Hub, notes_api,
rest_api and hypernews each read the row, called ``verify_password`` on the
hash they read, and some counted a failure against the sign-in lockout and
some did not; each then passed the hash it verified as ``expect_hash``. A
fifth application would write the sixth copy, and the ones that forgot the
lockout gave an attacker holding a stolen session unlimited guesses at the
password it was about to be changed away from.

What the fix is
---------------
``change_password(account, new, *, current_password=...)`` verifies the proof
against the hash the row holds when it is called — not the caller's instance,
which may be stale — in constant time whether the row has a password or not,
BEFORE the new password is judged. Given ``keep_session``, the proof runs under
that session's ``SessionAuth`` lockout for the request's address: a locked-out
address is ``PasswordAttemptsBlocked`` (429) and nothing is verified, a wrong
proof counts as a failed sign-in and is ``CurrentPasswordIncorrect`` (400,
``errors.current_password``), a right one clears the count. The write is then
conditional on the verified hash.

What this proves, by outcome
----------------------------
A wrong proof changes nothing: the row keeps its hash, the other sessions stay,
no ``PASSWORD_CHANGED`` row, and the error maps to the platform's 400 naming
``current_password``; it is refused before a weak new password is even judged.
A right proof changes the password. The proof is judged against the row, not
the stale instance a caller holds. Wrong proofs count against the address and
lock it: the next attempt, even with the right password, is refused with a
429 and nothing is written; a right proof clears the count.

Measured peak RSS: 142 MB (run JSON ``peak_rss_mb``).
"""

import asyncio
import contextlib
import json

from hyperdjango.auth import (
    CurrentPasswordIncorrect,
    KeptSession,
    PasswordAttemptsBlocked,
    PasswordValidationError,
    SessionAuth,
    change_password,
    verify_password,
)
from hyperdjango.auth.sessions import InMemorySessionStore
from hyperdjango.auth.user import User, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.exceptions import exception_to_response
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.security import SecurityEvent, SecurityLog, set_security_log
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
SECRET = "pwcc-session-secret-71be02c4"
FIRST = "violet-harbour-lantern-47"
SECOND = "quartz-meadow-signal-83"
THIRD = "amber-orchard-compass-19"


async def _new_user(db: Database, username: str) -> User:
    user = User(username=username, email=f"{username}@pwcc.test")
    user.set_password(FIRST)
    await user.save(db=db)
    return user


async def _stored_hash(db: Database, pk: int) -> str:
    row = await User.objects.using(db).filter(pk=pk).first()
    return row.password_hash


async def _changed_events(log: SecurityLog, user_id: int) -> list[dict]:
    for _ in range(20):
        await asyncio.sleep(0)
    rows = await log.get_by_event(SecurityEvent.PASSWORD_CHANGED, limit=100)
    return [r for r in rows if r["user_id"] == user_id]


def _kept(auth: SessionAuth, user_id: int) -> KeptSession:
    data = {"id": user_id, "username": f"u{user_id}"}
    session_id = auth.store.create(dict(data))
    request = Request(
        method="POST", path="/account", session_id=session_id, session=data
    )
    return KeptSession(auth, request, Response.json({"ok": True}))


async def _wrong_proof_changes_nothing(db: Database, log: SecurityLog) -> None:
    auth = SessionAuth(secret=SECRET, store=InMemorySessionStore())
    user = await _new_user(db, "pwcc-wrong")
    before = await _stored_hash(db, user.id)
    other = auth.store.create({"id": user.id})
    refused: CurrentPasswordIncorrect | None = None
    try:
        await change_password(
            user,
            SECOND,
            current_password="not-the-password",
            keep_session=_kept(auth, user.id),
        )
    except CurrentPasswordIncorrect as exc:
        refused = exc
    check("a wrong proof is refused", refused is not None)
    check("the row keeps its hash", await _stored_hash(db, user.id) == before)
    check("the other session stays", auth.store.get(other) is not None)
    check("nothing is recorded", await _changed_events(log, user.id) == [])
    response = exception_to_response(refused)
    body = json.loads(response.body)
    check(
        "the refusal is the platform's 400 naming current_password",
        response.status == 400 and "current_password" in body.get("errors", {}),
        repr(body),
    )
    try:
        await change_password(user, "password123", current_password="nope")
        judged = "none"
    except CurrentPasswordIncorrect:
        judged = "proof"
    except PasswordValidationError:
        judged = "policy"
    check(
        "the proof is judged before the new password is",
        judged == "proof",
        judged,
    )
    auth.close()


async def _right_proof_changes(db: Database) -> None:
    user = await _new_user(db, "pwcc-right")
    changed = await change_password(user, SECOND, current_password=FIRST)
    stored = await _stored_hash(db, user.id)
    check(
        "a right proof changes the password",
        changed is True
        and verify_password(SECOND, stored)
        and not verify_password(FIRST, stored),
    )


async def _proof_is_judged_against_the_row(db: Database) -> None:
    user = await _new_user(db, "pwcc-stale")
    stale = await User.objects.using(db).filter(pk=user.id).first()
    await change_password(user, SECOND, current_password=FIRST)
    try:
        await change_password(stale, THIRD, current_password=FIRST)
        old_proof = "accepted"
    except CurrentPasswordIncorrect:
        old_proof = "refused"
    check(
        "the password the stale instance was read with no longer proves anything",
        old_proof == "refused",
        old_proof,
    )
    changed = await change_password(stale, THIRD, current_password=SECOND)
    check(
        "the row's password does, through the stale instance",
        changed is True and verify_password(THIRD, await _stored_hash(db, user.id)),
    )


async def _lockout(db: Database) -> None:
    auth = SessionAuth(
        secret=SECRET,
        store=InMemorySessionStore(),
        max_login_attempts=2,
        login_lockout_seconds=300,
    )
    user = await _new_user(db, "pwcc-lock")
    before = await _stored_hash(db, user.id)
    kept = _kept(auth, user.id)
    ip = kept.request.client_ip
    for _ in range(2):
        with contextlib.suppress(CurrentPasswordIncorrect):
            await change_password(
                user, SECOND, current_password="guess", keep_session=kept
            )
    check(
        "wrong proofs count as failed sign-ins for the address",
        await auth.ais_login_blocked(ip),
    )
    blocked: PasswordAttemptsBlocked | None = None
    try:
        await change_password(user, SECOND, current_password=FIRST, keep_session=kept)
    except PasswordAttemptsBlocked as exc:
        blocked = exc
    check("a locked-out address is refused even with the right password", blocked)
    check("and nothing is written", await _stored_hash(db, user.id) == before)
    check(
        "the lockout is the platform's 429",
        exception_to_response(blocked).status == 429,
    )
    auth.close()

    fresh = SessionAuth(
        secret=SECRET, store=InMemorySessionStore(), max_login_attempts=2
    )
    other = await _new_user(db, "pwcc-clear")
    kept = _kept(fresh, other.id)
    with contextlib.suppress(CurrentPasswordIncorrect):
        await change_password(
            other, SECOND, current_password="guess", keep_session=kept
        )
    kept = _kept(fresh, other.id)
    await change_password(other, SECOND, current_password=FIRST, keep_session=kept)
    kept = _kept(fresh, other.id)
    with contextlib.suppress(CurrentPasswordIncorrect):
        await change_password(other, THIRD, current_password="guess", keep_session=kept)
    check(
        "a right proof clears the address's count",
        not await fresh.ais_login_blocked(kept.request.client_ip),
    )
    fresh.close()


async def main() -> bool:
    db = Database(DB_URL, max_size=8)
    await db.connect()
    set_db(db)
    log = SecurityLog(db)
    await log.ensure_table()
    set_security_log(log)
    try:
        await ensure_rbac_tables(db)
        await _wrong_proof_changes_nothing(db, log)
        await _right_proof_changes(db)
        await _proof_is_judged_against_the_row(db)
        await _lockout(db)
    finally:
        set_security_log(None)
        set_db(None)
        await db.disconnect()
    return finish()


if __name__ == "__main__":
    run_main(lambda: asyncio.run(main()))
