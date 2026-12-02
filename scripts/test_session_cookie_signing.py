#!/usr/bin/env python3
"""Session cookies are TokenEngine tokens, on every application, always.

What was wrong. ``SessionAuth`` had two cookie-signing paths. With a
``token_engine=`` it issued a TokenEngine token: HMAC over an XOR-obfuscated
payload, a per-token salt, and the signing key's version in the token so a key
can be rotated. Without one it fell back to a bare ``sign_data()`` HMAC — and
said so in a code comment, calling it "the default", while the project's own
conventions say every application with ``SessionAuth`` must configure a
``TokenEngine`` and forbid bare ``sign_data()`` cookies. One shipped service,
the organizations showcase, took the fallback, and booted without a word.

Why it mattered. A bare ``sign_data()`` cookie carries no key version, so an
operator on that path cannot rotate their session signing key without
invalidating every live session — the precise capability the convention exists
to preserve. Nothing was broken enough to notice: the cookie was still signed,
so the application looked correct while quietly having no rotation story.

What this proves. The fallback is gone rather than discouraged. A
``SessionAuth`` built with no engine still issues a versioned, salted token, so
two cookies for the same session differ; a cookie forged with the old
``sign_data(session_id, secret)`` spelling is rejected; a two-key engine
verifies a token minted under the older key while minting new ones under the
newer, which is rotation working. An empty secret — no signing material at all
— is refused at construction with a message naming the fix. Every shipped
service builds its session authentication with ``SessionAuth.from_settings()``,
whose engine holds one versioned key per configured secret.

Restoring either ``if self.token_engine is not None:`` branch fails the
round-trip and forgery checks.

# hyper-test: unit

Usage:
    uv run hyper-test session_cookie_signing
"""

import asyncio
import importlib
import pathlib

from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.native._crypto import sign_data, verify_signed_data
from hyperdjango.signing import SigningKey, TokenEngine
from hyperdjango.testkit import check, finish, run_main

SECRET = "session-signing-detector-secret-0123456789"
_ROOT = pathlib.Path(__file__).resolve().parent.parent


def check_no_bare_hmac_path() -> None:
    """An application that names no engine still gets a real token."""
    auth = SessionAuth(secret=SECRET)

    check(
        "construction: an engine is always present, never None",
        isinstance(auth.token_engine, TokenEngine),
        repr(auth.token_engine),
    )

    cookie = auth._sign_session_id("sess-abc")
    check(
        "round trip: the signed cookie verifies back to the session id",
        auth._verify_session_cookie(cookie) == "sess-abc",
        cookie,
    )
    check(
        "obfuscation: the session id is not readable in the cookie",
        "sess-abc" not in cookie,
        cookie,
    )
    check(
        "salt: two cookies for one session id differ",
        auth._sign_session_id("sess-abc") != auth._sign_session_id("sess-abc"),
    )

    forged = sign_data("sess-abc", SECRET)
    check(
        "forgery: a bare sign_data() cookie is refused",
        auth._verify_session_cookie(forged) is None,
        forged,
    )
    check(
        "forgery: and that spelling really is the one the fallback produced",
        verify_signed_data(forged, SECRET) == "sess-abc",
    )
    check(
        "tamper: a flipped character in the token is refused",
        auth._verify_session_cookie(cookie[:-1] + ("a" if cookie[-1] != "a" else "b"))
        is None,
    )


def check_rotation_is_possible() -> None:
    """The capability the convention exists for: rotate without signing out."""
    old = SigningKey(secret="retired-session-key-0123456789", version=1)
    new = SigningKey(secret="current-session-key-0123456789", version=2)

    yesterday = SessionAuth(secret=SECRET, token_engine=TokenEngine(keys=[old]))
    minted_before_rotation = yesterday._sign_session_id("sess-live")

    rotated = SessionAuth(secret=SECRET, token_engine=TokenEngine(keys=[new, old]))
    check(
        "rotation: a session minted under the retired key still authenticates",
        rotated._verify_session_cookie(minted_before_rotation) == "sess-live",
    )
    check(
        "rotation: new cookies are minted under the current key",
        SessionAuth(
            secret=SECRET, token_engine=TokenEngine(keys=[new])
        )._verify_session_cookie(rotated._sign_session_id("sess-new"))
        == "sess-new",
    )
    check(
        "rotation: once the retired key is dropped, its tokens stop verifying",
        SessionAuth(
            secret=SECRET, token_engine=TokenEngine(keys=[new])
        )._verify_session_cookie(minted_before_rotation)
        is None,
    )


def check_no_secret_is_refused() -> None:
    """No signing material at all is a refusal that names the fix."""
    error: Exception | None = None
    try:
        SessionAuth(secret="")
    except ValueError as exc:
        error = exc
    check(
        "construction: an empty secret raises",
        isinstance(error, ValueError),
        repr(error),
    )
    message = str(error) if error else ""
    check(
        "construction: the refusal names the setting and the engine",
        "SESSION_SECRET" in message and "TokenEngine" in message,
        message,
    )


def check_every_service_names_an_engine() -> None:
    """Every shipped service builds its SessionAuth from the settings, whose
    engine carries a versioned key per configured secret."""
    offenders: list[str] = []
    for app_file in sorted((_ROOT / "services").glob("*/app.py")):
        source = app_file.read_text()
        if "SessionAuth" not in source:
            continue
        if "SessionAuth.from_settings(" not in source:
            offenders.append(app_file.parent.name)
    check(
        "services: every SessionAuth is SessionAuth.from_settings()",
        not offenders,
        ", ".join(offenders),
    )


def check_session_flow_still_works() -> None:
    """A real create/read/destroy cycle over the in-memory store."""
    auth = SessionAuth(secret=SECRET, verify_auth_hash=False)

    async def run() -> tuple[str | None, str | None]:
        session_id = await auth._store_create({"id": 5, "username": "ada"})
        cookie = auth._sign_session_id(session_id)
        recovered = auth._verify_session_cookie(cookie)
        data = await auth._store_get(recovered) if recovered else None
        return recovered, (data or {}).get("username")

    recovered, username = asyncio.run(run())
    check(
        "flow: the cookie resolves to the stored session",
        recovered is not None and username == "ada",
        f"{recovered!r} {username!r}",
    )


def check_module_does_not_document_a_fallback() -> None:
    """The comment that contradicted the convention is gone from the source."""
    source = (_ROOT / "hyperdjango" / "auth" / "sessions.py").read_text()
    check(
        "source: no signing branch on token_engine remains",
        "if self.token_engine is not None:" not in source,
    )
    importlib.import_module("hyperdjango.auth.sessions")
    check(
        "source: the module still imports cleanly after the removal",
        True,
    )


def main() -> int:
    check_no_bare_hmac_path()
    check_rotation_is_possible()
    check_no_secret_is_refused()
    check_every_service_names_an_engine()
    check_session_flow_still_works()
    check_module_does_not_document_a_fallback()
    return finish()


if __name__ == "__main__":
    run_main(main)
