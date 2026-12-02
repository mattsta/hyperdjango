"""Every WebSocket session path finds the session under SESSION_COOKIE_NAME.

Three paths authenticate a WebSocket from its session cookie: the pre-upgrade
guard (``websocket_upgrade_guard``), the post-accept decorator
(``guard_websocket``) and ``@ws_authenticated``. ``@ws_authenticated`` read the
literal cookie name ``sessionid`` through a hand-written semicolon split, so an
operator who renamed the cookie got a working HTTP login and every
``@ws_authenticated`` socket closed 4001 with nothing logged. All three now
read ``ws.cookies`` / the handshake's ``Cookie`` header through the one cookie
parser, under ``SessionAuth.cookie_name``, and answer through
``SessionAuth.session_user``.

Proven by the condition: with the cookie renamed, a signed login session under
the NEW name authenticates on every path, and the same session under the old
literal name authenticates on none.
"""

# hyper-test: unit

import asyncio

from hyperdjango.auth.sessions import (
    PLATFORM_SESSION_SOURCE,
    PRINCIPAL_SESSION_KEY,
    InMemorySessionStore,
    SessionAuth,
)
from hyperdjango.auth.user import SessionUser
from hyperdjango.guard import Require
from hyperdjango.guard.websocket import (
    _authenticate_ws,
    guard_websocket,
    websocket_upgrade_guard,
)
from hyperdjango.realtime import ws_authenticated
from hyperdjango.testkit import check, finish, override_setting, run_main
from hyperdjango.testkit.wsdouble import RecordingWebSocket
from hyperdjango.websocket import UpgradeAdmission

RENAMED = "hd_session"
OLD_LITERAL = "sessionid"

USER = {"id": 7, "username": "carol", PRINCIPAL_SESSION_KEY: PLATFORM_SESSION_SOURCE}


def _signed(auth: SessionAuth) -> str:
    """A signed login session in ``auth``'s store."""
    return auth._sign_session_id(auth.store.create(dict(USER)))


def test_upgrade_guard_and_guard_websocket() -> None:
    """The pre-upgrade guard and guard_websocket, over an explicit SessionAuth."""
    with override_setting("SESSION_COOKIE_NAME", RENAMED):
        auth = SessionAuth(
            secret="cookie-name-test-secret", store=InMemorySessionStore()
        )
        check("SessionAuth takes SESSION_COOKIE_NAME", auth.cookie_name == RENAMED)
        token = _signed(auth)

        upgrade = websocket_upgrade_guard(auth, Require.authenticated())
        admitted = upgrade("/ws", "", {"cookie": f"{RENAMED}={token}"}, {})
        check(
            "upgrade guard admits the renamed cookie",
            isinstance(admitted, UpgradeAdmission) and admitted.user is not None,
            repr(admitted),
        )
        refused = upgrade("/ws", "", {"cookie": f"{OLD_LITERAL}={token}"}, {})
        check(
            "upgrade guard: the old literal name is no session",
            refused == 401,
            repr(refused),
        )

        user = asyncio.run(
            _authenticate_ws(
                RecordingWebSocket(headers={"cookie": f"other=1; {RENAMED}={token}"}),
                auth,
            )
        )
        check(
            "guard_websocket's resolver reads the renamed cookie",
            isinstance(user, SessionUser) and user.id == 7,
            repr(user),
        )

        seen: list[SessionUser] = []

        @guard_websocket(auth, Require.authenticated())
        async def handler(ws: RecordingWebSocket) -> None:
            seen.append(ws.user)

        ok_ws = RecordingWebSocket(headers={"cookie": f"{RENAMED}={token}"})
        asyncio.run(handler(ok_ws))
        check(
            "guard_websocket admits the renamed cookie",
            len(seen) == 1 and not ok_ws.closed,
        )

        old_ws = RecordingWebSocket(headers={"cookie": f"{OLD_LITERAL}={token}"})
        asyncio.run(handler(old_ws))
        check(
            "guard_websocket: the old literal name closes 4001",
            old_ws.closed and old_ws.close_code == 4001 and len(seen) == 1,
            f"code={old_ws.close_code}",
        )


def test_ws_authenticated_default_verifier() -> None:
    """@ws_authenticated with no explicit verifier: the platform default."""
    with override_setting("SESSION_COOKIE_NAME", RENAMED):
        auth = SessionAuth.from_settings()
        check("from_settings takes SESSION_COOKIE_NAME", auth.cookie_name == RENAMED)
        token = _signed(auth)

        seen: list[object] = []

        @ws_authenticated
        async def handler(ws: RecordingWebSocket, user: object) -> None:
            seen.append(user)

        ok_ws = RecordingWebSocket(headers={"cookie": f"{RENAMED}={token}"})
        asyncio.run(handler(ok_ws))
        check(
            "ws_authenticated admits the renamed cookie",
            len(seen) == 1 and isinstance(seen[0], SessionUser) and not ok_ws.closed,
            f"seen={seen!r} close={ok_ws.close_code}",
        )

        old_ws = RecordingWebSocket(headers={"cookie": f"{OLD_LITERAL}={token}"})
        asyncio.run(handler(old_ws))
        check(
            "ws_authenticated: the old literal name closes 4001",
            old_ws.closed and old_ws.close_code == 4001 and len(seen) == 1,
            f"code={old_ws.close_code}",
        )

    # Back on the default name the default verifier follows the setting again:
    # it is rebuilt when the cookie's name moves, not held from the first build.
    auth = SessionAuth.from_settings()
    token = _signed(auth)
    seen.clear()
    back_ws = RecordingWebSocket(headers={"cookie": f"{auth.cookie_name}={token}"})
    asyncio.run(handler(back_ws))
    check(
        "ws_authenticated follows the setting back",
        len(seen) == 1 and not back_ws.closed,
        f"close={back_ws.close_code}",
    )


def test_percent_encoded_cookie_reads_as_on_http() -> None:
    """The one parser percent-decodes, so a WS reads a cookie as HTTP does."""
    auth = SessionAuth(secret="cookie-name-test-secret", store=InMemorySessionStore())
    token = _signed(auth)
    encoded = f"%{ord(token[0]):02X}{token[1:]}"
    ws = RecordingWebSocket(headers={"cookie": f"{auth.cookie_name}={encoded}"})
    check(
        "the session cookie is read through the one parser (percent-decoded)",
        auth.session_cookie(ws.cookies) == token,
        repr(auth.session_cookie(ws.cookies)),
    )
    user = asyncio.run(_authenticate_ws(ws, auth))
    check(
        "a percent-encoded session cookie authenticates", isinstance(user, SessionUser)
    )


def main() -> bool:
    test_upgrade_guard_and_guard_websocket()
    test_ws_authenticated_default_verifier()
    test_percent_encoded_cookie_reads_as_on_http()
    return finish()


if __name__ == "__main__":
    run_main(main)
