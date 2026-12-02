# Sessions

Server-side session storage backed by PostgreSQL UNLOGGED tables for high performance. No JWT -- sessions are stored server-side with only a signed session ID in the cookie.

## Quick Start

```python
from hyperdjango import HyperApp
from hyperdjango.auth.db_sessions import DatabaseSessionStore
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.conf import get_setting
from hyperdjango.web_stack import WebProfile, use_web_stack

app = HyperApp(title="shop", database=get_setting("DATABASE_URL"))

# Signed with SESSION_SIGNING_KEYS (else SECRET_KEY); sessions kept in the
# shared PostgreSQL UNLOGGED table, so every process sees every session.
auth = SessionAuth.from_settings(store=DatabaseSessionStore())

# The standard stack: CSRF, security headers and the session layer, in the
# order the platform requires.
use_web_stack(app, WebProfile.BROWSER, session=auth)
```

```bash
uv run hyper setup --app app:app   # creates the session tables with every other table
```

The session tables are models (`HyperSession`), so `hyper setup` creates them
like any other table — an application never runs DDL at startup.

The `SessionAuth` middleware reads the signed session cookie on every request, validates it, and attaches `request.user` and `request.session_id` to the request object.

## Session Stores

HyperDjango provides two session backends. Both share the same API surface.

### InMemorySessionStore (Development)

Fast, single-process storage. Sessions are lost on restart.

```python
from hyperdjango.auth.sessions import InMemorySessionStore

store = InMemorySessionStore()  # lifetime: SESSION_COOKIE_AGE_SECONDS

# Uses SortedList for O(log n) expiry cleanup
# Uses user_id index for O(1) user session lookups
```

### DatabaseSessionStore (Production)

PostgreSQL UNLOGGED table for multi-server coordination.

```python
from hyperdjango.auth.db_sessions import DatabaseSessionStore

store = DatabaseSessionStore()  # its tables come from `hyper setup`
```

**Constructor parameters (both stores):**

| Parameter | Type          | Default | Description                                                                                       |
| --------- | ------------- | ------- | ------------------------------------------------------------------------------------------------- |
| `max_age` | `int \| None` | `None`  | Session lifetime in seconds. `None` reads `SESSION_COOKIE_AGE_SECONDS` (default `1209600`, 14 days). |

Leave it unset: the store's lifetime is the cookie's `Max-Age`, and one
setting keeps the two from disagreeing.

## DatabaseSessionStore Full API

### create(data) -> str

Create a new session. Returns a cryptographically random session ID (via `secrets.token_urlsafe(32)`).

```python
session_id = await store.create(
    {
        "user_id": user.id,
        "username": user.name,
        "role": "admin",
    }
)
# Returns: "Xk9f2m_L7dA..." (43-character URL-safe token)
```

The `data` dict is stored as JSONB in PostgreSQL. pg.zig returns native Python dicts on read -- no `json.loads` overhead. The session automatically expires after `max_age` seconds from creation.

If `data` contains a `user_id` or `id` key, that value is extracted and stored in the indexed `user_id` column for efficient per-user lookups. If `data` contains a `_session_hash` key, it is stored in the `session_hash` column for auth hash verification.

### get(session_id) -> dict | None

Retrieve session data by ID. Returns `None` if the session has expired or does not exist.

```python
data = await store.get(session_id)
# Returns: {"user_id": 1, "username": "alice", "role": "admin"}
# Returns: None if expired or not found
```

The query filters `WHERE expires_at > NOW()` so expired sessions are never returned even if they have not been cleaned up yet.

### update(session_id, data)

Replace session data and extend the expiry timer. The expiry is reset to `NOW() + max_age`.

```python
await store.update(
    session_id,
    {
        "user_id": 1,
        "username": "alice",
        "role": "admin",
        "theme": "dark",
    },
)
```

### delete(session_id)

Delete a single session immediately.

```python
await store.delete(session_id)
```

### invalidate_for_user(user_id)

Delete all sessions for a specific user. Use this for "log out everywhere" functionality.

```python
await store.invalidate_for_user(user.id)
```

### invalidate_by_hash(user_id, valid_hash)

Delete all sessions for a user where the `session_hash` column does not match `valid_hash`. Used for selective invalidation on password change -- only sessions created before the password change are destroyed.

```python
from hyperdjango.auth.sessions import get_session_auth_hash

new_hash = get_session_auth_hash(user.password_hash, secret)
await store.invalidate_by_hash(user.id, new_hash)
```

### get_user_sessions(user_id) -> list[dict]

List all active (non-expired) sessions for a user, ordered by creation time descending.

```python
sessions = await store.get_user_sessions(user.id)
# [
#     {"session_id": "abc...", "data": {...}, "created_at": ..., "expires_at": ...},
#     {"session_id": "def...", "data": {...}, "created_at": ..., "expires_at": ...},
# ]
```

Use this to build a "manage your sessions" UI where users can view and revoke individual sessions.

### touch(session_id)

Extend the session expiry without changing the data. Call this on active requests to implement sliding expiration.

```python
await store.touch(session_id)
# Resets expires_at to NOW() + max_age
```

### count() -> int

Count active (non-expired) sessions.

```python
active = await store.count()
# 42
```

### Expiry

`HyperSession` declares `Retention.at_expiry("expires_at")`: a session row is
deleted once it has expired, by the platform's one retention sweeper
([Retention](retention.md)). A read never returns an expired session whether
or not it has been swept yet.

```python
from hyperdjango.retention import add_retention_sweep, expire

add_retention_sweep(queue)  # a JobQueue: every declared table, hourly
await expire(HyperSession)  # one pass over the sessions, now
```

### Provisioning the tables

The store has no table method of its own: its tables are models
(`SESSION_MODELS` — the sessions, the auth epochs, the named generations and
the login-attempt windows), and `hyper setup` creates them with every other
table. Code that provisions a store directly calls the same authority, safe to
repeat:

```python
from hyperdjango.auth.db_sessions import ensure_session_tables

await ensure_session_tables()  # the tables `hyper setup` also creates
```

This creates the tables with the indexes the models declare, including
one on `expires_at` (cleanup) and one on `user_id` (per-user invalidation).

## Session Data Storage (JSONB)

Session data is stored in a PostgreSQL `JSONB` column. This means:

- Arbitrary nested data structures (dicts, lists, strings, numbers, booleans, null)
- Native indexing with GIN indexes if needed for querying session contents
- pg.zig returns JSONB as native Python dicts -- zero deserialization overhead
- Data is serialized via `fast_json_dumps` (native Zig SIMD JSON) on write

```python
# Store complex data
session_id = await store.create(
    {
        "user_id": user.id,
        "permissions": ["read", "write", "admin"],
        "preferences": {
            "theme": "dark",
            "language": "en",
            "notifications": True,
        },
    }
)

# Retrieved as native Python dict
data = await store.get(session_id)
theme = data["preferences"]["theme"]  # "dark"
```

## UNLOGGED Table Schema

Sessions use a PostgreSQL **UNLOGGED** table. UNLOGGED tables skip Write-Ahead Log (WAL) writes, providing 2-3x faster writes than regular tables. Data survives normal operation and restarts but is lost on a PostgreSQL crash. This is acceptable for sessions since users simply re-authenticate.

```sql
CREATE UNLOGGED TABLE IF NOT EXISTS hyper_sessions (
    session_id  VARCHAR(64) PRIMARY KEY,
    data        JSONB NOT NULL DEFAULT '{}',
    user_id     INTEGER,
    session_hash VARCHAR(64) DEFAULT '',
    created_at  TIMESTAMPTZ DEFAULT NOW(),
    expires_at  TIMESTAMPTZ NOT NULL
);

-- Indexes for efficient cleanup and user lookups
CREATE INDEX idx_sessions_expires ON hyper_sessions (expires_at);
CREATE INDEX idx_sessions_user ON hyper_sessions (user_id);
```

`data` is the application's session data, written and read whole. A
session's pending flash messages are not in it: each is a row of
`hyper_session_flash` (`HyperSessionFlash`, also UNLOGGED), as `hyper setup`
creates it from the model:

| Column       | Type        | Null / default | Notes                                                    |
| ------------ | ----------- | -------------- | -------------------------------------------------------- |
| `seq`        | BIGSERIAL   | primary key    | the order messages were added in                         |
| `session_id` | TEXT        | NOT NULL       | `REFERENCES hyper_sessions (session_id) ON DELETE CASCADE` |
| `message_id` | TEXT        | NOT NULL       | 1-64 characters; how a page spends the ones it showed    |
| `level`      | INTEGER     | NOT NULL       | `hyperdjango.messages.SUCCESS` and so on                 |
| `text`       | TEXT        | NOT NULL       | the message                                              |
| `created_at` / `updated_at` | TIMESTAMPTZ | NOT NULL | `TimestampMixin`                                   |

Index `idx_hyper_session_flash_order (session_id, seq)` serves the read, the
spend and the trim. A session read returns its rows under `"_messages"`,
oldest first, in the same statement. A write deletes the spent ids and the
oldest rows past the bound (50) and inserts the added messages, beside the
whole-`data` write, in one statement — so two requests of one session each
keep what they did: the messages one added are rows the other never names,
and a message one spent is gone for good. The rows go with their session: a
logout, `invalidate_for_user`, the retention sweep of an expired session
(`ON DELETE CASCADE`). `ensure_session_tables()` provisions both tables.

`InMemorySessionStore` keeps the list in the session it holds and applies a
request's change under its lock; the API (`hyperdjango.messages`) is the
same for both.

**Benefits of UNLOGGED tables for sessions:**

- No WAL writes means 2-3x faster INSERT/UPDATE/DELETE
- No replication lag (sessions are local to the PostgreSQL instance)
- Reduced disk I/O and WAL archive size
- Multiple app servers coordinate via the shared table
- Sessions are ephemeral data -- crash loss is acceptable

## Cookie Configuration

The `SessionAuth` middleware sets a secure signed cookie. The cookie contains only the signed session ID -- all session data lives server-side.

### SessionAuth.from_settings

```python
SessionAuth.from_settings(
    store=session_store,  # Session backend (default: the in-process store)
    cookie_name=None,  # Cookie name; None → SESSION_COOKIE_NAME
    get_user=get_user_fn,  # Async callback for auth hash verification
    verify_auth_hash=True,  # Enable session auth hash checking
)
```

| Parameter               | Type                   | Default                | Description                                                       |
| ----------------------- | ---------------------- | ---------------------- | ----------------------------------------------------------------- |
| `store`                 | session store          | `InMemorySessionStore` | Backend for session data                                          |
| `db`                    | `Database`             | `None`                 | Installs the RBAC `PermissionChecker` on every request            |
| `cookie_name`           | `str \| None`          | `None`                 | Name of the session cookie; `None` defers to the setting          |
| `get_user`              | callable               | `None`                 | `async (user_id) -> user_dict` for hash verification              |
| `verify_auth_hash`      | `bool`                 | `True`                 | Verify session hash on each request                               |
| `max_login_attempts`    | `int`                  | `10`                   | Failed sign-ins per client address before the lockout (`0` = off) |
| `login_lockout_seconds` | `int`                  | `300`                  | The lockout window                                                |
| `login_lockout`         | `LoginLockout \| None` | `None`                 | Where the counts live; `None` is this process's memory, `DatabaseLoginLockout` shares them across processes |

The signing keys are not an argument: they are `SESSION_SIGNING_KEYS` (newest
first, so a rotation is a settings change) or else `SECRET_KEY`, and outside
DEBUG a missing or weak one is refused by the setting's name. Neither is any
cookie attribute: every one comes from the settings below.

### Cookie settings

One resolver (`SessionAuth`'s cookie policy) reads these for every write of
the session cookie — a sign-in, a re-issue under `SESSION_SAVE_EVERY_REQUEST`,
a password change re-issuing the session — and for the logout that expires it,
so the expiring cookie carries the same `Domain` and `Path` and actually
replaces the stored one (a clear at another scope would leave the session
cookie in the browser beside an empty one).

| Setting                           | Default       | What it sets                                                                                                               |
| --------------------------------- | ------------- | -------------------------------------------------------------------------------------------------------------------------- |
| `SESSION_COOKIE_NAME`             | `"sessionid"` | The cookie's name (`cookie_name=` overrides it).                                                                           |
| `SESSION_COOKIE_AGE_SECONDS`      | `1209600`     | 14 days: the cookie's `Max-Age`, and the lifetime of every store built without `max_age`.                                  |
| `SESSION_COOKIE_PATH`             | `"/"`         | The cookie's `Path`.                                                                                                       |
| `SESSION_COOKIE_DOMAIN`           | `""`          | The cookie's `Domain`; empty sends no `Domain`, so the cookie belongs to the exact host. `.example.com` shares it with subdomains. |
| `SESSION_EXPIRE_AT_BROWSER_CLOSE` | `False`       | `True` omits `Max-Age`: a browser-session cookie. The stored session still expires after the store's `max_age`.          |
| `SESSION_COOKIE_SECURE`           | `True`        | `Secure`. The one authority for it — no constructor argument overrides it; turn it off only for a development server reached over plain HTTP. |
| `SESSION_COOKIE_HTTPONLY`         | `True`        | `HttpOnly`.                                                                                                                |
| `SESSION_COOKIE_SAMESITE`         | `"Lax"`       | `SameSite`: `Strict`, `Lax` or `None`.                                                                                     |
| `SESSION_SAVE_EVERY_REQUEST`      | `False`       | `True` re-issues the cookie on every response to a request that carries a session, with a fresh `Max-Age`, and adds `Vary: Cookie`. |

```bash
# A session shared by app.example.com and admin.example.com, under /app only
HYPER_SESSION_COOKIE_DOMAIN=.example.com \
HYPER_SESSION_COOKIE_PATH=/app \
HYPER_SESSION_COOKIE_AGE_SECONDS=28800 \
uv run hyper start --app app:app
```

`SESSION_SAVE_EVERY_REQUEST` moves the cookie's expiry, not the stored
session's: the row still expires `max_age` after it was created or last
updated. For a sliding window on the server too, touch the store as in
[Sliding Expiration](#sliding-expiration).

Never write the session cookie by hand (`response.headers["Set-Cookie"]`, a
bare `sign_data()` value): a cookie written outside the policy is not one
logout can clear, and not one the signing-key rotation can verify. Sign in
through `login_async()` or the [sign-in kit](auth.md#the-sign-in-kit).

## SessionAuth Middleware Setup

### Basic Setup

```python
from hyperdjango import HyperApp
from hyperdjango.auth.db_sessions import DatabaseSessionStore
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.web_stack import WebProfile, use_web_stack

app = HyperApp(database="postgres://localhost/myapp")

session_auth = SessionAuth.from_settings(store=DatabaseSessionStore())
use_web_stack(app, WebProfile.BROWSER, session=session_auth)
# The session tables: `uv run hyper setup --app app:app`, with every other table.
```

### Setup with Auth Hash Verification

To automatically invalidate sessions when a user changes their password, provide a `get_user` callback:

```python
async def get_user_by_id(user_id):
    return await User.objects.get(id=user_id)


session_auth = SessionAuth.from_settings(
    store=session_store,
    get_user=get_user_by_id,
    verify_auth_hash=True,
)
```

On every request, the middleware:

1. Reads the session cookie (named by `SESSION_COOKIE_NAME`)
2. Verifies the HMAC signature
3. Loads session data from the store
4. If `verify_auth_hash` is enabled and `_session_auth_hash` is in the session data, fetches the current user and verifies the hash matches
5. Sets `request.user` and `request.session_id`

## Login Flow

### Using login() / login_async()

An application signs people in through the [sign-in kit](auth.md#the-sign-in-kit)
(`mount_account_routes`, or `sign_in` for a handler of its own): it counts the
lockout, verifies the password once, builds the session and calls
`login_async()` for you. `login_async()` is the layer underneath, for code that
has already established who the account is; it handles session fixation
prevention, auth hash injection and the cookie in one call:

```python
from hyperdjango.auth.sessions import build_session_data


@app.post("/impersonation/end")
async def end_impersonation(request):
    account = await User.objects.get(id=original_account_id(request))
    response = Response.json({"id": account.id})
    # The platform session for the account: its groups, permissions and
    # field access, keyed by `id` (a `user_id` or `pk` key is refused).
    session = await build_session_data(account.id, app.db, username=account.username)
    await session_auth.login_async(response, session, request=request)
    return response
```

**Session fixation prevention:** When `request` is passed to `login_async()`, any pre-existing session is destroyed before creating a new one. This prevents an attacker from fixing a session ID before the user authenticates.

**Auth hash injection:** If `user_data` contains a `password_hash` field, `login_async()` automatically computes an HMAC-SHA256 hash and stores it as `_session_auth_hash` in the session data. This hash is verified on subsequent requests to detect password changes.

### Using login() (Sync Stores)

For `InMemorySessionStore` (sync), use the non-async `login()`:

```python
session_id = session_auth.login(response, user_data, request=request)
```

## Logout Flow

```python
@app.post("/logout")
async def logout(request):
    response = Response.json({"logged_out": True})
    if request.session_id:
        await session_auth.logout_async(response, request.session_id)
    return response
```

This deletes the session from the store and clears the cookie on the response.

## Reading Session Data in Views

After the `SessionAuth` middleware runs, every request has:

- `request.user` -- a `SessionUser` for a signed-in session, an `AnonymousUser`
  otherwise; never a raw dict
- `request.session_id` -- the raw session ID string (or `None`)

```python
@app.get("/profile")
async def profile(request):
    if not request.user.is_authenticated:
        raise HTTPException(401, "Not authenticated")
    return {"id": request.user.id, "username": request.user.username}
```

### With organizations

Installing [Organizations](organizations.md) materializes membership into the
session at login: `orgs`, `active_org_id`, `org_roles` and `org_permissions` are
written by a registered session enricher and reserved against application
writes. That is what makes organization resolution and the organization guards
free per request, and why changing the active organization rebuilds the session
rather than mutating it.

## Session Invalidation on Password Change

When a user changes their password, you should invalidate all their existing sessions. There are two strategies:

### Strategy 1: End Every Other Session — `change_password`

Immediate: every other device is signed out once the change commits, and the
session that made the change is kept under a new id. `change_password` is the
one writer of `hyper_users.password_hash` (a generic `update(password_hash=...)`
is refused), and it does every step — validation, the write, ending the other
sessions after COMMIT, re-issuing this one, the `PASSWORD_CHANGED` event:

```python
from hyperdjango.auth import KeptSession, change_password
from hyperdjango.auth.user import User


@app.post("/change-password")
async def change_password_view(request):
    body = await request.json()
    user = await User.objects.filter(id=request.user.id).first()
    response = Response.json({"changed": True})
    await change_password(
        user,
        body["new_password"],
        current_password=body["current_password"],
        keep_session=KeptSession(session_auth, request, response),
    )
    return response
```

The sign-in kit's `mount_account_routes` registers this route for you.

### Strategy 2: Lazy Hash Verification

Sessions are not deleted immediately. Instead, the `SessionAuth` middleware checks the `_session_auth_hash` on each request. When the password changes, the hash no longer matches, and the old session is silently invalidated on next access.

This is automatic when `verify_auth_hash=True` and `get_user` is configured. No explicit invalidation call is needed.

### Strategy 3: Selective Hash Invalidation

Delete only sessions with the old hash, keeping the current session alive:

```python
from hyperdjango.auth.sessions import get_session_auth_hash

new_hash = get_session_auth_hash(new_password_hash, secret)
await session_store.invalidate_by_hash(user_id, new_hash)
```

## An Authorization Change, and Ending a Session

These are two different things, and the platform has a verb for each.

A session is built carrying the answer to "what may this caller do" — groups,
permissions, memberships and per-organization roles, all materialized once at
login so the request path needs no database query. Revoking a role, removing a
member from an organization or transferring an organization changes that
answer. It does not make the credential invalid: the person is still who they
were, still signed in, and usually did not make the change. A password change,
or an operator revoking access, is the other case, and there the credential
itself is finished.

| You mean                                | Call                                  | What happens to a live session                                                                |
| --------------------------------------- | ------------------------------------- | --------------------------------------------------------------------------------------------- |
| this user's authorization moved         | `invalidate_user_sessions(user_id)`   | re-materialized from the database on its next request, which is then served under the new set |
| these users' authorization moved        | `invalidate_users_sessions(user_ids)` | the same, with every user's epoch raised by one store write                                   |
| the policy moved (group, hierarchy, …)  | `bump_policy_generation(db)`          | every session re-materializes on its next request; no user is named, nothing is written per user |
| this credential is finished             | `end_user_sessions(user_id)`          | deleted from every registered store; the next request is anonymous                            |

Both live in `hyperdjango.auth.permissions`. `SessionAuth` arms both when it is
constructed; nothing has to be wired by hand.

### The auth epoch and the policy generation

Login stamps two numbers into the session under reserved keys: the user's auth
epoch (`_auth_epoch`), raised by a change to that one user, and the policy
generation (`_policy_generation`), raised ONCE by a change to the policy
itself — a permission granted to or revoked from a group
(`grant_group_perm` / `revoke_group_perm`), a group re-parented
(`set_group_parent`), a group's field access (`set_field_access(group_id=)`),
an imported policy. Every request compares both stamps to the live pair; a
mismatch means the authorization set cached in the session is no longer true,
so the session is rebuilt exactly as a login builds it — the application's own
session keys carried across — restamped, written back to the store, and the
request carries on.

The policy generation is a row in `hyper_auth_generations` that the policy
write raises in its OWN transaction and that is adopted by the process only
after COMMIT: a policy write that rolls back announces nothing, and a request
that sees the new number can only rebuild from committed rows. A change to a
group with forty thousand members is one statement, not forty thousand.

One resolution does this: `SessionAuth.resolve(cookie)` — signature, store,
password hash, then the stamp pair — is what the HTTP middleware runs on every
request and what the WebSocket upgrade (`websocket_upgrade_guard`,
`guard_websocket`, `ws_authenticated`) runs on every handshake. The admin panel
keeps its own sessions and asks the same freshness question
(`stale_authorization_stamp`). On a fresh session the cost is the user's
cached epoch read plus one integer comparison — no database read. A demoted admin's very next request runs with the roles
they now have; the recipient of a transferred organization keeps the tab they
had open and gains the owner role in it.

```python
from hyperdjango.auth.permissions import bump_auth_epoch, invalidate_user_sessions

await invalidate_user_sessions(user.id)  # from an async write path
bump_auth_epoch(user.id)  # from a synchronous commit handler
```

A stale stamp still ENDS the session in one case: when there is nothing left to
rebuild for. No database, no user row any more, or an account that has been
deactivated — asked through the `get_user` callback when the application
supplied one, and otherwise of the platform's own user table, which is what
makes the admin's "deactivate" action land on an application that wired none.

`_auth_epoch` and `_policy_generation` are reserved session keys:
application writes through the `request.session` bridge are refused, because a
write of the live value would keep a stale authorization set alive
indefinitely.

### Where the epoch lives

The counter follows the sessions, because a counter in one process's memory
describes only that process's sessions. Each store declares which it is through
`is_process_shared`, and `SessionAuth` hands its store to the epoch authority:

- `DatabaseSessionStore` is shared. The epochs live in `hyper_auth_epochs`
  beside the sessions, and each process keeps a snapshot of what it last read
  for `AUTH_EPOCH_LOCAL_TTL_SECONDS` seconds (default 1.0; 0 reads on every
  authenticated request) — per user for the epoch, once per process for the
  policy generation. That window is the longest another app server can go on
  serving an authorization set a write has already replaced.
- `InMemorySessionStore` is not. The map stays in this process, where it is
  already complete — nothing outside can be holding a session it fails to
  describe.

A store that declares itself shared must implement `bump_auth_epochs` (many
users, one write), `read_auth_epochs` and `read_generation`; one that does not
is declined with a warning, rather than accepted into a deployment that would
look coordinated and not be.

### Ending a session everywhere

`end_user_sessions(user_id)` raises the epoch and then invokes every registered
session-invalidation hook, so each store drops that user's rows. `SessionAuth`
registers its store's `invalidate_for_user` on construction; the admin panel
registers its own. A store with no `invalidate_for_user` is left alone — the
epoch still refuses that session's next request.

`SessionAuth.close()` unregisters the hook, and stands the epoch authority down
when this instance's store is still the one in force. Tests that build several
applications in one process call it; two instances sharing one store register
the same bound method, which the registry holds once, so closing either
unregisters it for both.

## Session Auth Hash Security

The session auth hash is an HMAC-SHA256 computed from the user's password hash and the application secret:

```python
from hyperdjango.auth.sessions import get_session_auth_hash, verify_session_auth_hash

# Compute hash (stored in session on login)
session_hash = get_session_auth_hash(user.password_hash, app_secret)

# Verify hash (checked on each request by middleware)
is_valid = verify_session_auth_hash(stored_hash, user.password_hash, app_secret)
```

**How it works:**

1. On login, `HMAC-SHA256(password_hash, secret)` is computed and stored as `_session_auth_hash` in the session
2. On each request, the middleware recomputes the hash from the user's current `password_hash`
3. If the hashes do not match (constant-time comparison), the password has changed and the session is invalidated
4. The user must re-authenticate

This is inspired by Django's `get_session_auth_hash()` mechanism.

## Concurrent Session Management

### Viewing Active Sessions

Build a "manage sessions" page where users can see and revoke their sessions:

```python
@app.get("/settings/sessions")
async def list_sessions(request):
    sessions = await session_store.get_user_sessions(request.user["user_id"])
    return {
        "sessions": [
            {
                "id": s["session_id"][:8] + "...",  # Truncate for display
                "created": s["created_at"],
                "expires": s["expires_at"],
                "current": s["session_id"] == request.session_id,
            }
            for s in sessions
        ]
    }
```

### Revoking a Specific Session

```python
@app.post("/settings/sessions/{session_id}/revoke")
async def revoke_session(request, session_id: str):
    # Verify the session belongs to the current user
    sessions = await session_store.get_user_sessions(request.user["user_id"])
    session_ids = [s["session_id"] for s in sessions]
    if session_id not in session_ids:
        raise HTTPException(404, "Session not found")
    if session_id == request.session_id:
        raise HTTPException(400, "Cannot revoke current session")

    await session_store.delete(session_id)
    return {"revoked": True}
```

### Revoking All Other Sessions

```python
@app.post("/settings/sessions/revoke-all")
async def revoke_all_sessions(request):
    current_session_id = request.session_id
    sessions = await session_store.get_user_sessions(request.user["user_id"])
    for s in sessions:
        if s["session_id"] != current_session_id:
            await session_store.delete(s["session_id"])
    return {"revoked": len(sessions) - 1}
```

## Flash Messages via Sessions

Flash messages are one-time messages that survive a single redirect. They are stored in the session and cleared after retrieval.

```python
from hyperdjango.messages import (
    add_message,
    get_messages,
    success,
    error,
    info,
    warning,
)


@app.post("/items/create")
async def create_item(request):
    item = await Item.objects.create(name="New Item")
    success(request, "Item created!")
    return Response.redirect("/items/")


@app.get("/items/")
async def list_items(request):
    messages = get_messages(request)  # Retrieves AND clears
    items = await Item.objects.all()
    return render(
        request,
        "items/list.html",
        {
            "items": items,
            "messages": messages,
        },
    )
```

### Message Levels

| Function                            | Level       | Typical Use          |
| ----------------------------------- | ----------- | -------------------- |
| `success(request, text)`            | `"success"` | Operation completed  |
| `error(request, text)`              | `"error"`   | Operation failed     |
| `info(request, text)`               | `"info"`    | Informational notice |
| `warning(request, text)`            | `"warning"` | Non-critical warning |
| `add_message(request, level, text)` | custom      | Any custom level     |

### MessageMiddleware

For template-based applications, add the `MessageMiddleware` to automatically load messages into every request:

```python
from hyperdjango.messages import MessageMiddleware

app.add_middleware(MessageMiddleware)
```

Then in templates:

```html
{% for msg in messages %}
<div class="alert alert-{{ msg.level }}">{{ msg.text }}</div>
{% endfor %}
```

### Message Data Structure

Each message is a dict:

```python
{"level": "success", "text": "Item created!"}
```

Messages support custom levels -- pass any string as the level to `add_message()`.

## Expired Session Removal

Expired sessions are deleted by the platform's one retention sweeper, which
reads `HyperSession`'s `Meta.retention` (`Retention.at_expiry("expires_at")`)
and deletes in bounded batches:

```python
from hyperdjango.retention import add_retention_sweep

add_retention_sweep(queue, every_seconds=1800)  # every 30 minutes, on a JobQueue
```

An application with no job queue runs the same pass on its own
`TaskScheduler` + `TaskQueue` (`hyperdjango.tasks`), in every process that
adds it — harmless for a batched delete of what is past its window:

```python
from hyperdjango.retention import add_retention_sweep_in_process

add_retention_sweep_in_process(scheduler, task_queue, every_seconds=1800)
```

The same job expires every other table that declares a retention (security
log, rate-limit counters, idempotency keys, the database cache, and any of
the application's own); [Retention](retention.md) is the reference for
declaring one and running the sweep.

## Sliding Expiration

To extend session expiry on every active request (sliding window), use `touch()`:

```python
class SlidingSessionMiddleware:
    async def __call__(self, request, call_next):
        response = await call_next(request)
        if request.session_id:
            await session_store.touch(request.session_id)
        return response


app.use(SlidingSessionMiddleware())
```

This resets `expires_at` to `NOW() + max_age` on every request without rewriting the session data. Set `SESSION_SAVE_EVERY_REQUEST = True` as well, so the cookie's `Max-Age` slides with it instead of running out on its original schedule.

## Testing Sessions

Use `InMemorySessionStore` in tests for fast, isolated session testing:

```python
from hyperdjango.auth.sessions import SessionAuth, InMemorySessionStore
from hyperdjango.testing import TestClient

store = InMemorySessionStore(max_age=3600)
auth = SessionAuth.from_settings(store=store)
app.use(auth)

client = TestClient(app)

# Login
response = client.post("/login", json={"username": "alice", "password": "secret"})
assert response.status == 200

# Session cookie is automatically persisted by TestClient
response = client.get("/profile")
assert response.json()["username"] == "alice"

# Logout
response = client.post("/logout")
assert store.count() == 0
```
