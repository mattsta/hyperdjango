# hyper-test: unit
"""Session cookies are signed with keys the deployment's settings name.

What was wrong. Every bundled service built its session authentication by hand,
identically: ``TokenEngine(keys=[SigningKey(secret=get_setting(
"SESSION_SIGNING_KEY"), version=1)])`` and ``SessionAuth(secret=get_setting(
"SESSION_SECRET"), token_engine=...)``. The key version was a literal in
eighteen files, so rotating the session key meant a code edit in each of them
and signed every user out on the deploy; ``SESSION_SIGNING_KEY`` and
``SESSION_SECRET`` default to a fresh random value per process, so nothing
refused a production process that had been given neither; and the default
WebSocket resolver signed with ``SECRET_KEY`` directly, so it could not verify
a cookie any of those services issued.

What the fix is. ``SessionAuth.from_settings()`` is the one way an application
builds its session authentication. Its cookie keys come from
``signing.session_signing_keys()``: one per secret in ``SESSION_SIGNING_KEYS``
(newest first), else ``SECRET_KEY``, derived under the session family's own
label so no other signed value shares the key; the first signs and every one
verifies. The session auth hash is keyed by secrets derived the same way, and
a hash written under an older secret still verifies. Outside DEBUG a missing
or weak secret is refused by the setting's name; a DEBUG process with none
signs with a per-process secret. The default WebSocket resolver is built by
the same verb.

What this proves: the key is the derivation of the configured secret and
differs from the API-key family's key under the same secret; a cookie signed
before a rotation verifies after it, a new cookie is signed with the newest
secret, and dropping the old secret refuses the old cookie; a session auth
hash written before a rotation still verifies and a changed password does
not; production with no secret, or a weak one, is refused by name; DEBUG with
none signs with one stable per-process secret; the cookie name comes from
``SESSION_COOKIE_NAME``; and the default WebSocket resolver verifies a cookie
an application's own ``SessionAuth.from_settings()`` issued.
"""

import asyncio

from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.conf import SettingNotConfigured
from hyperdjango.native._crypto import hmac_sha256_hex, signing_key
from hyperdjango.realtime import _default_ws_session_auth
from hyperdjango.signing import (
    TokenEngine,
    api_key_signing_keys,
    session_signing_keys,
)
from hyperdjango.testkit import check, finish, override_setting, run_main

SECRET = "session-secret-0123456789abcdefghijklmnopq"
OLD_SECRET = "session-old-secret-0123456789abcdefghijklm"
NEW_SECRET = "session-new-secret-0123456789abcdefghijklm"


def _expected(secret: str, context: str) -> str:
    return hmac_sha256_hex(
        signing_key(secret), f"hyperdjango.session.v1:{context}".encode()
    )


def _production(*secrets: str):
    """DEBUG off with ``secrets`` as SESSION_SIGNING_KEYS."""
    return (
        override_setting("DEBUG", False),
        override_setting("SESSION_SIGNING_KEYS", list(secrets)),
    )


def test_keys_come_from_the_secret() -> None:
    print("\n── keys are derived from SECRET_KEY when no list is set ──")
    with (
        override_setting("DEBUG", False),
        override_setting("SESSION_SIGNING_KEYS", []),
        override_setting("SECRET_KEY", SECRET),
        override_setting("API_KEY_SECRETS", []),
    ):
        keys = session_signing_keys()
        check(
            "one key, the session-cookie derivation of SECRET_KEY",
            len(keys) == 1 and keys[0].secret == _expected(SECRET, "cookie"),
            str([k.version for k in keys]),
        )
        check(
            "the API-key family never shares a key with sessions",
            api_key_signing_keys("cookie").derive()[0].secret != keys[0].secret,
        )
        auth = SessionAuth.from_settings()
        try:
            check(
                "the SessionAuth signs with exactly those keys",
                auth.token_engine.decode_ref(TokenEngine(keys=keys).encode_ref("sid-0"))
                == "sid-0",
            )
            check(
                "the auth-hash secret is its own derivation, not the cookie key",
                auth.secret == _expected(SECRET, "auth_hash")
                and auth.secret != keys[0].secret,
            )
        finally:
            auth.close()


def test_rotation_keeps_old_cookies() -> None:
    print("\n── rotating is a settings change that signs nobody out ──")
    password_hash = "argon2id$old-password"

    def get_user(user_id: int) -> dict[str, str]:
        return {"password_hash": current_password[0]}

    current_password = [password_hash]
    first, second = _production(OLD_SECRET)
    with first, second:
        old = SessionAuth.from_settings(get_user=get_user)
        old_cookie = old._sign_session_id("sid-old")
        old_session = old._inject_session_hash(
            {"id": 7, "password_hash": password_hash}
        )
        old.close()
    first, second = _production(NEW_SECRET, OLD_SECRET)
    with first, second:
        rotated = SessionAuth.from_settings(get_user=get_user)
        try:
            check(
                "a cookie signed before the rotation still verifies",
                rotated._verify_session_cookie(old_cookie) == "sid-old",
            )
            new_cookie = rotated._sign_session_id("sid-new")
            old_only = TokenEngine(keys=session_signing_keys()[1:])
            newest_only = TokenEngine(keys=session_signing_keys()[:1])
            check(
                "a new cookie is signed with the newest secret",
                newest_only.decode_ref(new_cookie) == "sid-new"
                and old_only.decode_ref(new_cookie) is None,
            )
            check(
                "a session auth hash written before the rotation still verifies",
                asyncio.run(rotated._verify_session_hash(old_session)) is True,
            )
            current_password[0] = "argon2id$changed-password"
            check(
                "…and a changed password is still refused",
                asyncio.run(rotated._verify_session_hash(old_session)) is False,
            )
            current_password[0] = password_hash
        finally:
            rotated.close()
    first, second = _production(NEW_SECRET)
    with first, second:
        retired = SessionAuth.from_settings(get_user=get_user)
        try:
            check(
                "once the old secret is dropped its cookies are refused",
                retired._verify_session_cookie(old_cookie) is None,
            )
            check(
                "…and so are its session auth hashes",
                asyncio.run(retired._verify_session_hash(old_session)) is False,
            )
        finally:
            retired.close()


def test_missing_or_weak_secret() -> None:
    print("\n── production refuses a missing or weak secret by name ──")
    with (
        override_setting("DEBUG", False),
        override_setting("SESSION_SIGNING_KEYS", []),
        override_setting("SECRET_KEY", ""),
    ):
        try:
            SessionAuth.from_settings()
            check("production with no secret refuses to build", False)
        except SettingNotConfigured as exc:
            check(
                "the refusal names both settings",
                "SECRET_KEY" in str(exc) and "SESSION_SIGNING_KEYS" in str(exc),
                str(exc),
            )
    first, second = _production(NEW_SECRET, "short")
    with first, second:
        try:
            SessionAuth.from_settings()
            check("production refuses a weak listed secret", False)
        except SettingNotConfigured as exc:
            check(
                "the refusal names the weak entry",
                "SESSION_SIGNING_KEYS[1]" in str(exc),
                str(exc),
            )
    with (
        override_setting("DEBUG", False),
        override_setting("SESSION_SIGNING_KEYS", []),
        override_setting("SECRET_KEY", "too-short-secret"),
    ):
        try:
            SessionAuth.from_settings()
            check("production refuses a weak SECRET_KEY", False)
        except SettingNotConfigured as exc:
            check("the refusal names SECRET_KEY", "SECRET_KEY is" in str(exc), str(exc))
    with (
        override_setting("DEBUG", True),
        override_setting("SESSION_SIGNING_KEYS", []),
        override_setting("SECRET_KEY", ""),
    ):
        first_keys = session_signing_keys()
        auth = SessionAuth.from_settings()
        try:
            check(
                "DEBUG with no secret signs with one stable per-process secret",
                first_keys == session_signing_keys()
                and auth._verify_session_cookie(auth._sign_session_id("sid-9"))
                == "sid-9",
            )
        finally:
            auth.close()


def test_cookie_name_and_websocket_resolver() -> None:
    print("\n── cookie settings and the default WebSocket resolver ──")
    first, second = _production(SECRET)
    with first, second, override_setting("SESSION_COOKIE_NAME", "hd_session"):
        auth = SessionAuth.from_settings()
        try:
            check(
                "the cookie name comes from SESSION_COOKIE_NAME",
                auth.cookie_name == "hd_session",
                auth.cookie_name,
            )
            cookie = auth._sign_session_id("sid-ws")
            check(
                "the default WebSocket resolver verifies the application's cookie",
                _default_ws_session_auth()._verify_session_cookie(cookie) == "sid-ws",
            )
        finally:
            auth.close()


def main() -> int:
    test_keys_come_from_the_secret()
    test_rotation_keeps_old_cookies()
    test_missing_or_weak_secret()
    test_cookie_name_and_websocket_resolver()
    return finish()


if __name__ == "__main__":
    run_main(main)
