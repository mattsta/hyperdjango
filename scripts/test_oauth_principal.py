#!/usr/bin/env python3
"""An OAuth2 sign-in is a platform user or a namespaced outsider, never a stranger's id.

What was wrong: the callback stored the provider's raw subject as the
session's ``id`` — the key every session reader takes as a PLATFORM user id.
The permission queries bound it against ``hyper_users.id`` and the session
store indexed it as a user id, so a Google subject ``"12345"`` was platform
user 12345 to them: ending user 12345's sessions ended this OAuth session too.
The callback also called the sync ``login()`` on whatever store SessionAuth
had; on the database store that handed back coroutines nobody awaited — the
session the request arrived with was never deleted (the fixation rotation was
skipped). And consumed ``state`` values were remembered by one process only,
so a state could be replayed once against every other server process.

What the fix is: the session carries the provider subject under
``oauth2_subject``; with ``OAuth2(resolve_user=...)`` it is the linked
platform user (``id``/``user_id``) or the sign-in is refused (403); without
one it is an external principal named ``oauth2:<provider>:<subject>`` with no
platform id. The callback awaits ``login_async``. Consumed states go through a
nonce store; ``DatabaseOAuthNonceStore`` is shared by every process.

This proves, through the real callback over a database session store: the
pre-login session is deleted and the new one exists; with a resolver the
session is the platform user and keeps the subject apart; without one it has
no platform id, a namespaced username, and ending platform user 12345's
sessions leaves it alone; a resolver answering None refuses with 403; a state
consumed through one OAuth2 instance is refused by another sharing the store
(a second process); ``keep_tokens=False`` keeps no tokens.

Measured peak RSS: ~140 MB.

# hyper-test: db_isolated
"""

import asyncio
from unittest.mock import patch

from hyperdjango.app import HyperApp
from hyperdjango.auth.db_sessions import DatabaseSessionStore, ensure_session_tables
from hyperdjango.auth.oauth2 import (
    DatabaseOAuthNonceStore,
    OAuth2,
    OAuthNonce,
    generate_state,
    google,
)
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.database import Database, set_db
from hyperdjango.exceptions import HTTPException
from hyperdjango.models import create_table_for_model
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
SECRET = "s" * 40
SUBJECT = "12345"
PROFILE = {
    "sub": SUBJECT,
    "email": "person@example.com",
    "email_verified": True,
    "name": "Person",
    "picture": "",
}


async def fake_exchange(provider, code, redirect_uri, code_verifier=None):
    return {"access_token": "at", "refresh_token": "rt", "expires_in": 3600}


async def fake_userinfo(provider, access_token):
    return dict(PROFILE)


async def link_to_42(identity) -> int | None:
    return 42 if identity["id"] == SUBJECT else None


async def link_nobody(identity) -> int | None:
    return None


def build(store, nonce_store, resolver=None, keep_tokens=True):
    app = HyperApp()
    auth = SessionAuth(secret=SECRET, store=store, verify_auth_hash=False)
    app.use(auth)
    oauth = OAuth2(
        secret=SECRET,
        nonce_store=nonce_store,
        resolve_user=resolver,
        keep_tokens=keep_tokens,
    )
    oauth.add_provider(google(client_id="id", client_secret="cs"))
    oauth.set_session_auth(auth)
    app.use(oauth)
    return app, auth, oauth


def callback(app, auth, old_session_id: str | None, state: str):
    client = TestClient(app)
    client._cookies["hyper_pkce_verifier"] = "v" * 50
    if old_session_id is not None:
        client._cookies[auth.cookie_name] = auth._sign_session_id(old_session_id)
    with (
        patch("hyperdjango.auth.oauth2.exchange_code", fake_exchange),
        patch("hyperdjango.auth.oauth2.fetch_userinfo", fake_userinfo),
    ):
        resp = client.get(
            "/auth/google/callback",
            query_string=f"state={state}&code=abc",
            headers={"host": "app.example"},
        )
    signed = client._cookies.get(auth.cookie_name, "")
    new_id = auth._verify_session_cookie(signed) if signed else None
    return resp, new_id


def test_linked_account(db: Database) -> None:
    print("\n── a sign-in linked to a platform account ──")
    store = DatabaseSessionStore()
    app, auth, _ = build(store, DatabaseOAuthNonceStore(db), resolver=link_to_42)
    old_id = asyncio.run(store.create({"username": "planted"}))
    resp, new_id = callback(app, auth, old_id, generate_state(SECRET, "google"))
    check("the callback redirects", resp.status in (302, 303, 307), resp.status)
    check(
        "the session the request arrived with is deleted",
        asyncio.run(store.get(old_id)) is None,
    )
    data = asyncio.run(store.get(new_id)) if new_id else None
    check("the new session exists", data is not None, repr(new_id))
    if data is None:
        return
    check(
        "the session is the linked platform user",
        data.get("id") == 42 and "user_id" not in data,
        repr(data),
    )
    check(
        "the provider subject is kept apart",
        data.get("oauth2_subject") == SUBJECT
        and data.get("oauth2_provider") == "google",
        repr(data),
    )


def test_external_principal(db: Database) -> None:
    print("\n── a sign-in with no linked account ──")
    store = DatabaseSessionStore()
    nonces = DatabaseOAuthNonceStore(db)
    app, auth, _ = build(store, nonces)
    state = generate_state(SECRET, "google")
    resp, new_id = callback(app, auth, None, state)
    data = asyncio.run(store.get(new_id)) if new_id else None
    check("the new session exists", data is not None, repr(resp.status))
    if data is None:
        return
    check(
        "it carries no platform id",
        "id" not in data and "user_id" not in data,
        repr(data),
    )
    check(
        "its username is namespaced by provider",
        data.get("username") == f"oauth2:google:{SUBJECT}",
        repr(data),
    )
    asyncio.run(store.invalidate_for_user(int(SUBJECT)))
    check(
        "ending platform user 12345's sessions leaves it alone",
        asyncio.run(store.get(new_id)) is not None,
    )

    print("\n── a consumed state, as another process sees it ──")
    _, _, other = build(DatabaseSessionStore(), DatabaseOAuthNonceStore(db))
    try:
        asyncio.run(other._consume_nonce(state))
        check("another instance sharing the store refuses the replay", False)
    except HTTPException as exc:
        check(
            "another instance sharing the store refuses the replay",
            exc.status_code == 400 and "already used" in str(exc.detail),
        )
    resp, _ = callback(app, auth, None, state)
    check("the same instance refuses the replay too", resp.status == 400, resp.status)


def test_refused_and_tokens(db: Database) -> None:
    print("\n── refusal and tokens ──")
    store = DatabaseSessionStore()
    app, auth, _ = build(store, DatabaseOAuthNonceStore(db), resolver=link_nobody)
    resp, _ = callback(app, auth, None, generate_state(SECRET, "google"))
    check("a resolver answering None refuses with 403", resp.status == 403, resp.status)

    app, auth, oauth = build(
        DatabaseSessionStore(), DatabaseOAuthNonceStore(db), keep_tokens=False
    )
    _, new_id = callback(app, auth, None, generate_state(SECRET, "google"))
    check(
        "keep_tokens=False keeps no tokens",
        new_id is not None and oauth.get_tokens(new_id) is None,
    )


def main() -> bool:
    db = Database(DB_URL, max_size=8)
    asyncio.run(db.connect())
    set_db(db)
    asyncio.run(ensure_session_tables(db, drop=True))
    asyncio.run(create_table_for_model(OAuthNonce, db=db, drop=True))
    test_linked_account(db)
    test_external_principal(db)
    test_refused_and_tokens(db)
    asyncio.run(db.disconnect())
    return finish()


if __name__ == "__main__":
    run_main(main)
