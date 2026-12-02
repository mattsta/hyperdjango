"""
Authentication now leaves a record: counted, and written to the audit log.

# hyper-test: unit

What was wrong
--------------
``hyperdjango/security.py`` declares seventeen security event types. The
framework emitted four of them, and ``hyperdjango/auth/`` — six thousand lines
owning login, logout, password reset and sessions — emitted none. A login
happened, a logout happened, a reset link went out, a session was destroyed
because someone's password changed, and each left no metric and no row.

That is worse than having no event type at all. After a compromised account
the first question is "when did this user log in, from where, and how many
failures preceded it", and the operator who goes looking finds a
``hyper_security_log`` table, a ``LOGIN_FAILED`` member in the enum, and no
rows of that kind — which reads as evidence of absence rather than absence of
instrumentation. ``record_failed_login`` in particular tracked every failed
credential check purely to decide lockout, and then forgot it.

What this proves
----------------
Each path emits both signals, because they answer different questions: the
counter gives the rate without a database, the row gives the actor.

* A login records LOGIN_SUCCESS with the user id from the session data.
* A logout records LOGOUT with the identity read BEFORE the request user is
  reset to anonymous — after the reset there is nobody left to name.
* A failed credential check records LOGIN_FAILED with the address.
* A forged session cookie records INVALID_TOKEN, and a session dropped for a
  stale authorization epoch records SESSION_DESTROYED, while a merely expired
  cookie writes no row at all — an unauthenticated caller must not be able to
  drive one insert per request.
* A password reset request records PASSWORD_RESET_REQUESTED whether or not the
  address matched, a rejected reset token records INVALID_TOKEN, and a
  completed reset records PASSWORD_RESET_COMPLETED after the password is
  actually written.
* An audit log that raises does not break the authentication decision.

Reverting any single emission leaves its event absent from both the recorder
and the counter, and fails only that path's checks.
"""

import asyncio
from unittest.mock import patch

from hyperdjango.auth import password_reset as _password_reset
from hyperdjango.auth.permissions import bump_auth_epoch
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.conf import DEFAULTS
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.security import (
    SecurityEvent,
    _pending_writes,
    set_security_log,
)
from hyperdjango.telemetry import disable, enable
from hyperdjango.telemetry.metrics import collect_prometheus_text
from hyperdjango.testkit import check, finish, run_main

SECRET = "test-only-session-secret-0123456789abcdef"
AUTH_SERIES = "hyperdjango_auth_events_total"


class RecordedEvent:
    """One row the framework asked the audit log to write."""

    def __init__(self, event, user_id, ip, path, detail) -> None:
        self.event = event
        self.user_id = user_id
        self.ip = ip
        self.path = path
        self.detail = detail

    def __repr__(self) -> str:
        return (
            f"RecordedEvent({self.event.value}, user_id={self.user_id}, "
            f"ip={self.ip!r}, path={self.path!r}, detail={self.detail!r})"
        )


class RecordingLog:
    """Stands in for SecurityLog, keeping the rows in memory.

    Implements the two methods the framework calls. `raises` turns it into the
    broken-audit-log case, which must never reach the caller.
    """

    def __init__(self, raises: bool = False) -> None:
        self.rows: list[RecordedEvent] = []
        self.raises = raises

    async def log(
        self,
        event,
        *,
        user_id=None,
        ip=None,
        user_agent=None,
        path=None,
        detail=None,
    ) -> None:
        if self.raises:
            raise RuntimeError("audit log is down")
        self.rows.append(RecordedEvent(event, user_id, ip, path, detail))

    async def log_from_request(self, event, request, *, user_id=None, detail=None):
        if self.raises:
            raise RuntimeError("audit log is down")
        if user_id is None and request.user is not None:
            user_id = request.user.id
        self.rows.append(
            RecordedEvent(event, user_id, request.client_ip, request.path, detail)
        )

    def events(self) -> list[SecurityEvent]:
        return [row.event for row in self.rows]

    def first(self, event: SecurityEvent) -> RecordedEvent | None:
        for row in self.rows:
            if row.event is event:
                return row
        return None


def _series_value(event: SecurityEvent) -> float:
    text = collect_prometheus_text().decode("utf-8")
    prefix = f'{AUTH_SERIES}{{event="{event.value}"}} '
    for line in text.splitlines():
        if line.startswith(prefix):
            try:
                return float(line[len(prefix) :])
            except ValueError:
                return 0.0
    return 0.0


def _request(path: str = "/login", cookies: dict[str, str] | None = None) -> Request:
    headers = {"host": "test.local", "user-agent": "detector/1.0"}
    if cookies:
        headers["cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
    return Request(method="POST", path=path, headers=headers)


class _FakeDB:
    """The two database calls the password-reset flow makes."""

    def __init__(self, row: dict[str, object] | None) -> None:
        self.row = row
        self.executed: list[tuple] = []

    async def query_one(self, sql: str, *params):
        return self.row

    async def execute(self, sql: str, *params) -> int:
        self.executed.append((sql, params))
        # The affected-row count Database.execute returns: the reset's
        # conditional UPDATE matched the one row it names.
        return 1


async def _noop_mail(**kwargs) -> None:
    return None


# ── Session paths ───────────────────────────────────────────────────────────


def _check_login_logout() -> None:
    log = RecordingLog()
    set_security_log(log)
    auth = SessionAuth(secret=SECRET, verify_auth_hash=False)

    before = _series_value(SecurityEvent.LOGIN_SUCCESS)

    async def do_login() -> str:
        response = Response(status=200, headers={})
        return await auth.login_async(
            response, {"id": 77, "username": "ada"}, _request()
        )

    session_id = asyncio.run(do_login())
    row = log.first(SecurityEvent.LOGIN_SUCCESS)
    check("a login writes an audit row", row is not None, repr(log.events()))
    check(
        "the login row names the user",
        row is not None and row.user_id == 77,
        repr(row),
    )
    check(
        "a login moves the login_success counter",
        _series_value(SecurityEvent.LOGIN_SUCCESS) == before + 1,
        f"{before} -> {_series_value(SecurityEvent.LOGIN_SUCCESS)}",
    )

    log.rows.clear()

    async def do_logout() -> None:
        request = _request("/logout")
        request.user = _User(77)
        response = Response(status=200, headers={})
        await auth.logout_async(response, session_id, request)

    asyncio.run(do_logout())
    row = log.first(SecurityEvent.LOGOUT)
    check("a logout writes an audit row", row is not None, repr(log.events()))
    check(
        "the logout row names the user who was signed in",
        row is not None and row.user_id == 77,
        repr(row),
    )


class _User:
    """A signed-in identity, as the framework puts it on a request."""

    def __init__(self, user_id: int) -> None:
        self.id = user_id
        self.username = "ada"
        self.is_authenticated = True


def _check_failed_login() -> None:
    log = RecordingLog()
    set_security_log(log)
    auth = SessionAuth(secret=SECRET, verify_auth_hash=False)
    before = _series_value(SecurityEvent.LOGIN_FAILED)

    async def fail_one() -> None:
        auth.record_failed_login(
            "203.0.113.9", request=_request(), detail="invalid password"
        )
        # The synchronous path schedules its write on the running loop. Await
        # those writes themselves rather than yielding for a moment and
        # hoping: the pending set is exactly the work that has to finish.
        await asyncio.gather(*list(_pending_writes))

    asyncio.run(fail_one())
    row = log.first(SecurityEvent.LOGIN_FAILED)
    check("a failed login writes an audit row", row is not None, repr(log.events()))
    check(
        "the failed-login row carries the detail",
        row is not None and row.detail == "invalid password",
        repr(row),
    )
    check(
        "a failed login moves the login_failed counter",
        _series_value(SecurityEvent.LOGIN_FAILED) == before + 1,
        f"{before} -> {_series_value(SecurityEvent.LOGIN_FAILED)}",
    )


def _check_session_invalidation() -> None:
    log = RecordingLog()
    set_security_log(log)
    auth = SessionAuth(secret=SECRET, verify_auth_hash=False)

    async def call_next(request):
        return Response(status=200, headers={})

    # A cookie whose signature does not verify — somebody is probing.
    asyncio.run(
        auth(
            _request("/", cookies={auth.cookie_name: "forged.not-a-signature"}),
            call_next,
        )
    )
    check(
        "a forged session cookie writes an invalid-token row",
        SecurityEvent.INVALID_TOKEN in log.events(),
        repr(log.events()),
    )

    # A well-signed cookie for a session the store no longer holds: the routine
    # expiry case. Counted by session_auth_total, deliberately not written.
    log.rows.clear()
    signed = auth._sign_session_id("a-session-that-is-gone")
    asyncio.run(auth(_request("/", cookies={auth.cookie_name: signed}), call_next))
    check(
        "an expired session writes no audit row",
        log.rows == [],
        repr(log.events()),
    )

    # A live session whose authorization set changed underneath it: the session
    # is dropped and the caller served as anonymous, which is a decision whose
    # actor and time a security team asks about later.
    log.rows.clear()

    async def login_then_revoke() -> str:
        response = Response(status=200, headers={})
        return await auth.login_async(
            response, {"id": 91, "username": "hopper"}, _request()
        )

    session_id = asyncio.run(login_then_revoke())
    bump_auth_epoch(91)
    log.rows.clear()
    stale_cookie = auth._sign_session_id(session_id)
    asyncio.run(
        auth(_request("/", cookies={auth.cookie_name: stale_cookie}), call_next)
    )
    check(
        "a session dropped for a stale authorization epoch is recorded",
        SecurityEvent.SESSION_DESTROYED in log.events(),
        repr(log.events()),
    )


# ── Password reset ──────────────────────────────────────────────────────────


def _check_password_reset() -> None:
    log = RecordingLog()
    set_security_log(log)
    user_row = {
        "id": 12,
        "username": "ada",
        "email": "ada@example.com",
        "password_hash": "argon2-hash",
        "last_login": None,
    }

    with (
        patch.object(_password_reset, "get_db", lambda: _FakeDB(user_row)),
        patch.object(_password_reset, "send_mail", _noop_mail),
    ):
        asyncio.run(
            _password_reset.request_password_reset(
                "ada@example.com", "https://example.test", secret_key=SECRET
            )
        )
    row = log.first(SecurityEvent.PASSWORD_RESET_REQUESTED)
    check("a reset request is recorded", row is not None, repr(log.events()))
    check(
        "the reset-request row names the account",
        row is not None and row.user_id == 12,
        repr(row),
    )

    # An address with no account: the caller is told nothing, the operator is.
    log.rows.clear()
    with (
        patch.object(_password_reset, "get_db", lambda: _FakeDB(None)),
        patch.object(_password_reset, "send_mail", _noop_mail),
    ):
        answer = asyncio.run(
            _password_reset.request_password_reset(
                "nobody@example.test", "https://example.test", secret_key=SECRET
            )
        )
    check("an unknown address still answers True", answer is True)
    check(
        "a reset request for an unknown address is still recorded",
        SecurityEvent.PASSWORD_RESET_REQUESTED in log.events(),
        repr(log.events()),
    )

    # A token that does not verify.
    log.rows.clear()
    with patch.object(_password_reset, "get_db", lambda: _FakeDB(user_row)):
        ok, _message = asyncio.run(
            _password_reset.confirm_password_reset(
                12, "1700000000-deadbeef", "N3w-passphrase!", secret_key=SECRET
            )
        )
    check("a forged reset token is still refused", ok is False)
    check(
        "a rejected reset token is recorded",
        SecurityEvent.INVALID_TOKEN in log.events(),
        repr(log.events()),
    )

    # The real thing.
    log.rows.clear()
    generator = _password_reset.get_token_generator(SECRET)

    class _TokenUser:
        id = 12
        password_hash = "argon2-hash"
        last_login = None

    token = generator.make_token(_TokenUser())
    db = _FakeDB(user_row)
    # The write itself is change_password's (scripts/test_password_change_verb.py
    # proves it against a real database); here it is the call the reset makes.
    changes: list[tuple[int, str | None]] = []

    async def _change(account, new_password, *, db=None, expect_hash=None, via=""):
        changes.append((account.user_id, expect_hash))
        return True

    with (
        patch.object(_password_reset, "get_db", lambda: db),
        patch.object(_password_reset, "change_password", _change),
    ):
        ok, _message = asyncio.run(
            _password_reset.confirm_password_reset(
                12, token, "N3w-passphrase!", secret_key=SECRET
            )
        )
    check("a valid reset succeeds", ok is True, _message)
    check(
        "the password change is made, bound to the hash the token signed",
        changes == [(12, "argon2-hash")],
        repr(changes),
    )
    check(
        "a completed reset is recorded",
        SecurityEvent.PASSWORD_RESET_COMPLETED in log.events(),
        repr(log.events()),
    )


# ── The audit log must never break the decision ─────────────────────────────


def _check_broken_audit_log() -> None:
    set_security_log(RecordingLog(raises=True))
    auth = SessionAuth(secret=SECRET, verify_auth_hash=False)
    before = _series_value(SecurityEvent.LOGIN_SUCCESS)

    async def do_login() -> str:
        response = Response(status=200, headers={})
        return await auth.login_async(
            response, {"id": 5, "username": "grace"}, _request()
        )

    session_id = asyncio.run(do_login())
    check("a broken audit log does not break the login", bool(session_id))
    check(
        "the event is still counted when the write fails",
        _series_value(SecurityEvent.LOGIN_SUCCESS) == before + 1,
        f"{before} -> {_series_value(SecurityEvent.LOGIN_SUCCESS)}",
    )


def main() -> bool:
    DEFAULTS["SESSION_COOKIE_SECURE"] = False
    enable()
    try:
        _check_login_logout()
        _check_failed_login()
        _check_session_invalidation()
        _check_password_reset()
        _check_broken_audit_log()
    finally:
        set_security_log(None)
        disable()
    return finish()


if __name__ == "__main__":
    run_main(main)
