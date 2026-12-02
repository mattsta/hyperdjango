# hyper-test: unit
"""@ws_authenticated without a verifier resolves through ONE SessionAuth.

What was wrong. ``realtime._default_ws_session_auth()`` built a new
``SessionAuth`` on every WebSocket handshake that did not pass its own. A
``SessionAuth`` is an installation, not a value: its constructor writes the
session cookie age onto the shared default store, registers the store's
session-ending hook, offers the store to the auth-epoch authority and records
it with the process-scope registry. So every connect re-ran all of that
against process-wide state, and each connection was resolved by a different
object than the one before it, where the rule is one ``SessionAuth.resolve``
for HTTP, the admin gate and the WebSocket upgrade.

What the fix is. The default is built once per process and reused, and built
again only when the signing key it was built with is no longer the configured
one; the one it replaces is not closed, since closing would unregister the
default store's hook that an application's own ``SessionAuth`` over the same
store shares.

What this proves: repeated calls and repeated handshakes resolve through the
same object; the session-invalidation hook list does not grow; a signed
session in the default store authenticates on every handshake; a changed
signing key yields a new resolver, and a token signed under the old key is
then refused.
"""

import asyncio

from hyperdjango.auth import permissions as _permissions
from hyperdjango.auth.sessions import PRINCIPAL_SESSION_KEY, _store
from hyperdjango.realtime import _default_ws_session_auth, ws_authenticated
from hyperdjango.testkit import check, finish, override_setting, run_main
from hyperdjango.testkit.wsdouble import RecordingWebSocket


def main() -> bool:
    seen: list[int] = []

    @ws_authenticated
    async def handler(ws, user):
        seen.append(user.id)

    with override_setting("SECRET_KEY", "ws-default-secret-one-0123456789"):
        first = _default_ws_session_auth()
        hooks_before = len(_permissions._session_invalidation_hooks)
        check(
            "repeated calls return the same resolver",
            all(_default_ws_session_auth() is first for _ in range(50)),
        )
        session_id = _store.create(
            {"id": 41, "username": "ws-default", PRINCIPAL_SESSION_KEY: "hyper_users"}
        )
        token = first._sign_session_id(session_id)
        for _ in range(5):
            asyncio.run(handler(RecordingWebSocket(f"token={token}")))
        check(
            "every handshake authenticates the signed session",
            seen == [41] * 5,
            str(seen),
        )
        check(
            "…through the same resolver",
            _default_ws_session_auth() is first,
        )
        check(
            "the session-invalidation hook list did not grow",
            len(_permissions._session_invalidation_hooks) == hooks_before,
        )

    with override_setting("SECRET_KEY", "ws-default-secret-two-0123456789"):
        second = _default_ws_session_auth()
        check("a changed signing key yields a new resolver", second is not first)
        check("…which is then reused", _default_ws_session_auth() is second)
        refused = RecordingWebSocket(f"token={token}")
        asyncio.run(handler(refused))
        check(
            "a token signed under the old key is refused",
            refused.close_code == 4001 and seen == [41] * 5,
            f"{refused.close_code} {seen}",
        )
    return finish()


if __name__ == "__main__":
    run_main(main)
