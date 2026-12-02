"""
Session-based authentication using TokenEngine-signed cookies.

No JWT. Sessions are stored server-side with pluggable backends:
- InMemorySessionStore: fast, single-process (default for development)
- DatabaseSessionStore: PostgreSQL UNLOGGED table (production, multi-server)

The cookie contains only a signed session ID, and it is always a TokenEngine
token: HMAC over an XOR-obfuscated payload with a per-token salt, carrying the
signing key's version. ``SessionAuth.from_settings()`` keys it from the
deployment's settings, one key per listed secret, so a key rotates without
signing every live session out.

Usage:
    # In-memory (development); keys from SESSION_SIGNING_KEYS, else SECRET_KEY
    app.use(SessionAuth.from_settings())

    # PostgreSQL-backed (production, multi-server coordination)
    # Table DDL from HyperSession model via `hyper setup`
    store = DatabaseSessionStore(max_age=86400)
    app.use(SessionAuth.from_settings(store=store))

Rotating the signing key is prepending a secret to SESSION_SIGNING_KEYS: every
listed secret still verifies, so nobody is signed out.
"""

import asyncio
import hmac
import threading
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import ClassVar, Protocol
from urllib.parse import urlparse

from sortedcontainers import SortedList

from hyperdjango.auth.permissions import (
    AUTH_EPOCH_SESSION_KEY,
    ORG_GENERATION_SESSION_KEY,
    POLICY_GENERATION_SESSION_KEY,
    AuthorizationStamp,
    PermissionChecker,
    current_authorization_stamp,
    live_authorization_stamp,
    register_session_invalidation_hook,
    reset_auth_epoch_authority,
    set_auth_epoch_store,
    stale_authorization_stamp,
    unregister_session_invalidation_hook,
)
from hyperdjango.auth.user import AnonymousUser, SessionUser, User
from hyperdjango.clock import unix_time
from hyperdjango.conf import get_setting
from hyperdjango.database import Database, get_db
from hyperdjango.extensions import Registry, require_async_callable
from hyperdjango.flash import (
    FLASH_KEY,
    FlashChange,
    FlashSession,
    merge_flash,
)
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.logging import logger as _logger
from hyperdjango.middleware.ordering import IdentityEstablisher, MiddlewareOrder
from hyperdjango.native._crypto import (
    hmac_sha256_hex,
    signing_key,
    token_urlsafe,
)
from hyperdjango.process_scope import AuthorityRole, install_authority
from hyperdjango.request import Request
from hyperdjango.response import CookiePolicy, Response
from hyperdjango.security import (
    SecurityEvent,
    arecord_auth_event,
    record_auth_event,
)
from hyperdjango.signing import (
    SigningKey,
    TokenEngine,
    session_auth_hash_secrets,
    session_signing_keys,
)
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.types import SessionData, UserID

# ── Native telemetry (zero cost when disabled) ──────────────────────────────
#
# Per-request session-auth outcome counter. The `result` label is a small
# bounded enum (no_cookie / invalid_cookie / not_found / unknown_principal /
# hash_mismatch / epoch_stale / epoch_rebuilt / ok) so cardinality stays fixed
# regardless of traffic shape. `unknown_principal` is a stored session that
# names somebody and records no platform account source — it was not written by
# a sign-in. `epoch_rebuilt` is the authorization set moving under a live
# session and being recomputed; `epoch_stale` is one that could not be, and
# was therefore dropped.

_session_auth_total = _tel_metrics.CounterVec(
    "hyperdjango_session_auth_total",
    "Session authentication outcomes by result.",
    label_names=("result",),
)

# ── Session auth hash ─────────────────────────────────────────────────────
# Inspired by Django's get_session_auth_hash(): HMAC of the password hash
# using the app secret. Stored in the session on login, verified on each
# request. When a user changes their password, the hash changes, and all
# old sessions become invalid (forcing re-login everywhere).
#
# This is a lazy invalidation strategy: sessions aren't deleted immediately,
# but silently fail auth check on next request. This avoids needing to find
# and delete all sessions for a user on password change — the verification
# catches it naturally.

_SESSION_HASH_KEY = "_session_auth_hash"


def _default_db() -> Database | None:
    """The application's database, or None when it has not configured one.

    ``get_db`` raises when no ``DATABASE_URL`` is set, which is a correct
    answer to a query and the wrong one here: a rebuild that cannot reach a
    database has to fall back to dropping the session, not turn a request into
    a 500.
    """
    try:
        return get_db()
    # blind-except: any reason the default database is unreachable is the same
    # reason here — there is nothing to rebuild a session from.
    except Exception:
        return None


# Which session-lookup outcomes are worth an audit row, and as what. Keyed by
# the same literals `_session_auth_total` uses, so the two can never disagree
# about what happened; outcomes absent from this map are counted and not
# written (see the call site for why `not_found` is one of them).
_SESSION_AUDIT_EVENTS: frozendict[str, SecurityEvent] = frozendict(
    {
        "invalid_cookie": SecurityEvent.INVALID_TOKEN,
        "hash_mismatch": SecurityEvent.SESSION_DESTROYED,
        "epoch_stale": SecurityEvent.SESSION_DESTROYED,
    }
)

# ── Authorization-change session re-materialization ────────────────────────
#
# An RBAC or membership change (a role revoked, a member removed, an
# organization suspended, an organization transferred) must not leave the
# user's live sessions serving the authorization set they were built under.
# One mechanism does that, and it does not end anybody's session:
#
#   Login stamps the user's current auth epoch and the policy generation into
#   the session under ``_auth_epoch`` / ``_policy_generation``, and every
#   request compares both stamps to the live values. A mismatch means the set
#   frozen into this session is no longer the true one — the user's own
#   authorization moved, or the policy did (a group's permissions, the role
#   hierarchy, a group's field access) — so the session is REBUILT from the
#   database and the request continues under the set that is now true. It is
#   dropped only when there is nothing to rebuild from, or nothing to rebuild
#   for.
#
# The epoch lives wherever the sessions do — in a DatabaseSessionStore when
# that is what serves them, so a change made by one app server reaches the
# sessions every other one is holding; in this process's memory when the store
# is this process's memory. ``SessionAuth`` tells the epoch authority which it
# has (``set_auth_epoch_store``).
#
# Ending a session is the other thing, and ``end_user_sessions`` is what does
# it: it fires the registered store hooks, of which this instance's store is
# one. A logout, a password change and an operator revoking access take that
# path; an authorization change does not.
#
# A request costs at most one epoch read, reused for ``AUTH_EPOCH_LOCAL_TTL_SECONDS``
# seconds, plus one integer comparison against the adopted policy generation;
# nothing at all from the database when the store is process-local.
#
# ONE decision, ``SessionAuth.resolve``: the HTTP middleware and the WebSocket
# upgrade both call it, and the admin panel's gate asks the same freshness
# question (``stale_authorization_stamp``) of its own sessions.
_AUTH_EPOCH_KEY = AUTH_EPOCH_SESSION_KEY
_POLICY_GENERATION_KEY = POLICY_GENERATION_SESSION_KEY

# ── Whose session: the platform account ────────────────────────────────────
#
# A session names its account by one number, ``id``, and that number is a key
# of ``hyper_users``: the platform's user table is the one account source.
# Everything that reads a session's authorization from the database — the
# groups, permissions and field access a login or a rebuild loads, the password
# hash the session auth hash is derived from, whether the account is still
# active — reads it for that row. An application keeps its own account data in
# a profile keyed by the platform user (``ProfileMixin``), never in a second
# user table whose ids would collide with the platform's.
#
# A session still records where its account lives, under
# ``PRINCIPAL_SESSION_KEY``: only ``build_session_data`` and ``login`` write it,
# so it is the positive marker that a session was built by a sign-in and not
# by an application writing keys through ``request.session``; and ``resolve``
# serves a session only when it records the platform source — one with an
# identity and no recorded source, or any other source, is anonymous.

#: The session key a session's account source is recorded under.
PRINCIPAL_SESSION_KEY = "_principal"

#: The one account source a session is resolved in: the platform's
#: ``hyper_users`` table. Compared against every session a request presents,
#: so pinned.
PLATFORM_SESSION_SOURCE = immortal("hyper_users")

#: The one key a session names its account by. ``user_id`` and ``pk`` are
#: refused when a session is written, by name, so that every reader — the
#: stores' per-user index, the stamp check, a rebuild, ``SessionUser.id`` —
#: reads the account from one place.
SESSION_ID_KEY = "id"
_NONCANONICAL_ID_KEYS = immortal(frozenset({"user_id", "pk"}))


def _refuse_noncanonical_identity(data: SessionData) -> None:
    """Refuse a session keyed by anything but ``id``, naming the key."""
    for key in _NONCANONICAL_ID_KEYS:
        if key in data:
            raise ValueError(
                f"a session names its account by {SESSION_ID_KEY!r}, not "
                f"{key!r}: every reader of a session (the store's per-user index, "
                f"the authorization stamp, a rebuild, SessionUser.id) reads "
                f"{SESSION_ID_KEY!r}; build the session with "
                f"build_session_data(user_id, db, ...) or key it {SESSION_ID_KEY!r}"
            )


# Every N failed-login records, sweep IPs whose attempts aged out of the lockout
# window so a distributed brute-force can't grow the tracking dict without bound.
_LOGIN_SWEEP_INTERVAL = 1000


def get_session_auth_hash(password_hash: str, secret: str) -> str:
    """Compute the session auth hash from a user's password hash.

    This is an HMAC-SHA256 of the password_hash keyed by the app secret.
    Changes whenever the password changes, invalidating all existing sessions.
    """
    return session_auth_hash_with_key(password_hash, secret.encode())


def verify_session_auth_hash(
    session_hash: str, password_hash: str, secret: str
) -> bool:
    """Verify a stored session hash against the current password hash.

    Uses constant-time comparison to prevent timing attacks.
    """
    return verify_session_auth_hash_with_key(
        session_hash, password_hash, secret.encode()
    )


def session_auth_hash_with_key(password_hash: str, key: bytes) -> str:
    """:func:`get_session_auth_hash` over key bytes already derived from the
    secret — the form a long-lived signer holds (``SessionAuth`` derives its
    key once with ``signing_key``), so a session's hash never re-encodes the
    shared secret string per request. Same digest, same wire format."""
    return hmac_sha256_hex(key, password_hash.encode())


def verify_session_auth_hash_with_key(
    session_hash: str, password_hash: str, key: bytes
) -> bool:
    """:func:`verify_session_auth_hash` over key bytes already derived from the
    secret; constant-time."""
    return hmac.compare_digest(
        session_hash, session_auth_hash_with_key(password_hash, key)
    )


# ── Async-framework user accessor ──────────────────────────────────────────
#
# Async views need to read the request user without blocking the event loop.
# ``Request.auser()`` is an ``async def`` method returning ``request.user``,
# so every place that sets ``request.user`` serves both:
#
#     user = await request.auser()
#
# while ``request.user`` keeps working unchanged for sync code. It reads the
# attribute, so it never re-hits the session store, always agrees with
# ``request.user``, and is safe to await any number of times. It used to be a
# ``functools.partial`` built per request; on 3.15 every call of a partial takes
# references on its function, args and keywords, and the method allocates
# nothing to carry the user (docs/performance-ramp.md rule 18).


def _set_auth_user(request: Request, user: object) -> None:
    """Set ``request.user`` — the one place SessionAuth decides who a request
    is. ``await request.auser()`` (a method of ``Request``) answers the same
    object."""
    request.user = user


# ── request.session bridge ──────────────────────────────────────────────────
#
# The standalone stack has no request.session by default — SessionAuth only
# exposed request.user / request.session_id. Flash messages (hyperdjango.messages)
# and any code that reads/writes request.session therefore silently fell back to
# a per-request dict that did not survive a redirect. SessionAuth now attaches a
# `_SessionDict` as request.session and persists it to the session store after
# the response — but only when it was actually mutated, so read-only requests
# never touch the store.

# A session authenticates a user only when it carries a positive marker, and
# the marker is its account source (PRINCIPAL_SESSION_KEY), which only
# login() and build_session_data() write: an ALLOW-LIST, not an "anything that
# isn't flash" deny-list, because the request.session bridge lets an
# *anonymous* request persist arbitrary keys (cart, form-wizard state,
# dismissed-banner flags) and a deny-list would promote any such session to
# authenticated on the next request.
#
# These are the keys that NAME somebody. A session that carries one of them and
# no recorded source was not written by login — or records a source other than
# the platform's — and is refused rather than served as anonymous-with-an-id.
# The account itself is named by ``id`` alone; ``username`` without an ``id``
# is an account the platform holds no row for (an external OAuth2 principal).
_AUTH_IDENTITY_KEYS = immortal(frozenset({"user_id", "id", "pk", "username"}))

# SECURITY (privilege escalation): identity and authorization are established
# ONLY by login()/build_session_data(), which write the user_data dict DIRECTLY
# to the session store — never through the request.session bridge. Application
# code that reaches request.session[...] is therefore untrusted with respect to
# these keys: because the session cookie is server-signed, an anonymous request
# that could set e.g. session["user_id"] = 999 (or session["groups"] =
# ["superuser"]) would have that value load back as trusted state on its next
# request — a self-escalation to any user/role. The _SessionDict bridge below
# refuses application writes to these keys, closing the escalation at its source.
# Trusted session data loaded from the store still populates them, because
# dict construction bypasses the write guard (see _SessionDict.__init__).
_RESERVED_SESSION_KEYS = frozenset(
    {
        "user_id",
        "id",
        "pk",
        "username",
        "groups",
        "permissions",
        "is_staff",
        "is_superuser",
        "role",
        "field_access",
        # Organizational membership state, written only by the session
        # enrichers below. Membership, the active organization and the roles and
        # permissions materialized under it are authorization state exactly like
        # ``groups``: an application (or anonymous) write through the
        # request.session bridge would otherwise be a self-grant of membership
        # in any organization, which the resolver trusts without a database read.
        "orgs",
        "orgs_total",
        "active_org_id",
        "org_roles",
        "org_permissions",
        _SESSION_HASH_KEY,
        # The auth-epoch stamp is what makes an RBAC/membership change revoke
        # this session on its next request. An application write could reset it
        # to the live epoch and keep a revoked session alive indefinitely.
        _AUTH_EPOCH_KEY,
        # The policy-generation stamp, for the same reason.
        _POLICY_GENERATION_KEY,
        # The organizations' generation stamp, for the same reason.
        ORG_GENERATION_SESSION_KEY,
        # The account source: an application write could forge the marker
        # that says a sign-in built this session.
        PRINCIPAL_SESSION_KEY,
    }
)
# Both sets above are read by name on a request path — the identity set once
# per session that is examined, the reserved set once per key written through
# the bridge — and a module-level name loaded per call is a reference count
# every thread in the process writes. They are constants for the life of the
# process, so they are pinned and the loads stop costing anything.
immortal(_RESERVED_SESSION_KEYS)

# The keys build_session_data derives for itself, from the database, every time
# it runs. Everything else in a session dict was put there by the application
# or by the caller that built it, and a REBUILD has to carry it across or it is
# gone — see carry_forward_session below.
_DERIVED_SESSION_KEYS = frozenset(
    {
        "id",
        "groups",
        "permissions",
        "is_staff",
        "is_superuser",
        "field_access",
        "orgs",
        "orgs_total",
        "active_org_id",
        "org_roles",
        "org_permissions",
        "password_hash",
        _SESSION_HASH_KEY,
        _AUTH_EPOCH_KEY,
        _POLICY_GENERATION_KEY,
        ORG_GENERATION_SESSION_KEY,
        PRINCIPAL_SESSION_KEY,
    }
)


def carry_forward_session(session: dict[str, object]) -> dict[str, object]:
    """The part of ``session`` a rebuild must preserve.

    Rebuilding rather than mutating is what keeps a session's authorization
    state consistent with the facts it was computed from — but the session
    holds more than authorization state. A username, a role label, a cart, a
    flash message, an application's own identity fields: none of those are
    derivable from the database, and a rebuild that passes only ``(id,
    username)`` drops every one of them silently.

    This returns exactly the keys the rebuild will NOT produce for itself, to
    be handed back to :func:`build_session_data` as ``**extra``. The derived
    keys are deliberately excluded: carrying a stale ``groups`` or ``orgs``
    forward would defeat the reason the session is being rebuilt at all.
    """
    return {
        key: value for key, value in session.items() if key not in _DERIVED_SESSION_KEYS
    }


# Session enrichers run at the end of build_session_data, after groups,
# permissions and field access are resolved, so an enricher sees the finished
# core session and may extend it (the organizations package materializes
# membership here). Registration is process-wide and idempotent: an opt-in
# package registers once at install time and the core never imports it.
#
# The registry is the platform's shared named authority keyed by the callable
# itself — an enricher names nothing else, and keying by it is what makes the
# one duplicate policy say the right thing here: the same enricher twice is a
# no-op. Registration is not import-time-only (an installer can run while the
# process is already serving), so it needs the lock and the copy-on-write
# publication the primitive brings, rather than a list appended to while a
# login is walking it.

type SessionEnricher = Callable[[int, object, dict], Awaitable[None]]

_SESSION_ENRICHERS: Registry[SessionEnricher, SessionEnricher] = Registry(
    subject="session enricher", call="register_session_enricher"
)


def register_session_enricher(fn: SessionEnricher) -> None:
    """Register an async ``(user_id, db, session) -> None`` session enricher.

    The callable is invoked at the end of :func:`build_session_data` with the
    session dict built so far and may add keys to it. Registering the same
    callable twice is a no-op, so an installer that runs per application in one
    process does not enrich twice.

    The enricher is AWAITED, so a plain function is refused here: awaiting its
    result would raise inside a login, far from this registration, and every
    login would fail until the registration was found.

    An enricher that raises ABORTS the login (see :func:`build_session_data`);
    it must therefore only raise when the data it materializes is genuinely
    unavailable.
    """
    require_async_callable(fn, owner="register_session_enricher", param="fn")
    _SESSION_ENRICHERS.register(fn, fn)


def unregister_session_enricher(fn: SessionEnricher) -> None:
    """Remove a previously registered enricher. Unknown callables are ignored."""
    _SESSION_ENRICHERS.unregister(fn)


def _is_user_session(data: dict) -> bool:
    """True when session data represents a logged-in user (not flash/anon state).

    Gated on the account source only login() and build_session_data() record,
    so anonymous sessions created solely to carry flash messages or app state
    across a redirect never authenticate.
    """
    return PRINCIPAL_SESSION_KEY in data


def _names_someone(data: dict) -> bool:
    """Whether ``data`` carries a key that names an account."""
    return any(k in data for k in _AUTH_IDENTITY_KEYS)


def _session_user_id(data: SessionData) -> UserID | None:
    """The user id a session authenticates as, or None.

    One reading, of the one key a session names its account by, shared by the
    auth-hash check, the auth-epoch check and the stores' per-user index so
    none of them can disagree about whose session this is.
    """
    return data.get(SESSION_ID_KEY)


def _is_reserved(key: object) -> bool:
    """Reserved auth keys may only be established by auth.login()/logout(),
    never by an application (or anonymous) write through request.session."""
    if key in _RESERVED_SESSION_KEYS:
        _logger.warning(
            "request.session[{key!r}] ignored: reserved auth key cannot be "
            "set via the session bridge; use auth.login() to establish "
            "identity.",
            key=key,
        )
        return True
    return False


class _SessionDict(FlashSession):
    """A session-data dict that records whether it was mutated.

    Backs ``request.session``. SessionAuth persists it to the store after the
    response only when ``modified`` is True, keeping the no-write hot path free
    of any store round-trip. The mutation record and the flash-message change
    are :class:`~hyperdjango.flash.FlashSession`'s; this class adds the guard
    that refuses an application write to a key only a sign-in may set.
    """

    # The slots are the base's; this subclass adds none.
    # slots-required: a @dataclass cannot model a ``dict`` subclass.
    __slots__ = ()

    # Every method below names ``dict`` rather than reaching it through a
    # zero-argument ``super()``. A zero-argument ``super()`` compiles to a
    # ``__class__`` free variable, so each call loads a closure cell — one
    # object every thread in the process shares, and a contended reference
    # count on a mapping that is built once per request carrying a session and
    # written through for every flash message and every page's own state.
    # Naming the base is the identical call with no cell, and this class is
    # final in practice: nothing subclasses it, and its base overrides none of
    # the methods below, so there is no MRO between it and ``dict`` for a
    # named base to skip.

    def __setitem__(self, key, value):
        if _is_reserved(key):
            return
        dict.__setitem__(self, key, value)
        self.modified = True

    def __delitem__(self, key):
        dict.__delitem__(self, key)
        self.modified = True

    def pop(self, *args):
        result = dict.pop(self, *args)
        self.modified = True
        return result

    def popitem(self):
        result = dict.popitem(self)
        self.modified = True
        return result

    def clear(self):
        if self:
            self.modified = True
        dict.clear(self)

    def setdefault(self, key, default=None):
        if _is_reserved(key):
            return dict.get(self, key, default)
        self.modified = True
        return dict.setdefault(self, key, default)

    def update(self, *args, **kwargs):
        incoming = dict(*args, **kwargs)
        filtered = {k: v for k, v in incoming.items() if not _is_reserved(k)}
        if filtered:
            self.modified = True
            dict.update(self, filtered)


# One mapping class for the process, and every method above is found by walking
# its MRO from an instance a request owns — the same reason `request.headers`'
# class is pinned.
pin_class(_SessionDict)


class InMemorySessionStore:
    """In-memory session store for development.

    Fast, single-process only. Sessions lost on restart.

    Uses SortedList for O(log n) expiry cleanup and user_id index
    for O(1) user session lookups instead of full-dict scans.

    ``is_process_shared`` is False. Everything this store holds lives in one
    process, so the auth epoch that decides whether those sessions still carry
    a true authorization set stays there too: nothing outside this process can
    be holding a session this process's counter fails to describe.
    """

    is_process_shared: bool = False

    def __init__(self, max_age: int | None = None):
        # None reads SESSION_COOKIE_AGE_SECONDS: a store's lifetime is the
        # session cookie's, and a number written here was a copy that
        # disagreed with it (a day against the setting's two weeks).
        if max_age is None:
            max_age = get_setting("SESSION_COOKIE_AGE_SECONDS")
        self._sessions: dict[str, dict[str, SessionData | float]] = {}
        # Sorted by expiry time for O(log n + k) cleanup
        self._expiry_index: SortedList = SortedList(key=lambda x: x[0])
        # user_id → {session_ids} for O(1) user invalidation
        self._user_index: defaultdict[UserID, set[str]] = defaultdict(set)
        self.max_age = max_age
        self._is_async = False
        # THREAD SAFETY: _sessions, _expiry_index (a SortedList) and _user_index
        # form a single consistent data structure that must be mutated together.
        # Under free-threading (no GIL) concurrent access corrupts the SortedList
        # (IndexError), double-deletes dict keys (KeyError), mutates sets while
        # iterating (RuntimeError) and diverges the indexes (orphaned entries →
        # missed session revocation). Every method that reads or mutates this
        # trio holds this single lock. Internal helpers whose names end in
        # ``_locked`` (and ``_remove_session``) assume it is already held and
        # must NEVER be called without it (the lock is non-reentrant).
        self._lock = threading.Lock()

    def _user_id_for(self, data: SessionData) -> UserID | None:
        """The account a session names (its ``id``), for the per-user index."""
        return _session_user_id(data)

    def create(self, data: SessionData) -> str:
        """Create a new session, return session ID."""
        session_id = token_urlsafe(32)
        created = unix_time()
        with self._lock:
            self._sessions[session_id] = {
                "data": data,
                "created": created,
            }
            expires_at = created + self.max_age
            self._expiry_index.add((expires_at, session_id))
            uid = self._user_id_for(data)
            if uid is not None:
                self._user_index[uid].add(session_id)
        return session_id

    def get(self, session_id: str) -> SessionData | None:
        """Get session data by ID. Returns None if expired or missing."""
        expired_user_id: UserID | None = None
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return None
            if unix_time() - session["created"] > self.max_age:
                expired_user_id = self._user_id_for(session["data"])
                self._remove_session(session_id, session)
            else:
                return session["data"]
        # Outside the lock: the event write must not hold the store shut. This
        # is the one place the platform can tell an EXPIRED session from an
        # unknown one — a caller that sees only None cannot, and a store that
        # filters expiry in its query (the database one) cannot either without
        # a second query per anonymous request. Only a session the store
        # actually held reaches here, so nothing a caller invents can drive it.
        record_auth_event(SecurityEvent.SESSION_EXPIRED, user_id=expired_user_id)
        return None

    def update(
        self, session_id: str, data: SessionData, flash: FlashChange | None = None
    ):
        """Update session data.

        Every key is replaced by ``data`` except the flash messages, which are
        the held list with ``flash`` applied — under the same lock, so two
        requests' changes to the list both land.
        """
        with self._lock:
            session = self._sessions.get(session_id)
            if session is not None:
                # bounded: the keys of one session's data, which this store
                # already holds
                data = {k: v for k, v in data.items() if k != FLASH_KEY}
                pending = merge_flash(session["data"].get(FLASH_KEY) or [], flash)
                if pending:
                    data[FLASH_KEY] = pending
                # Remove old expiry entry
                old_expires = session["created"] + self.max_age
                self._expiry_index.discard((old_expires, session_id))
                # Remove old user index
                old_uid = self._user_id_for(session["data"])
                if old_uid is not None and session_id in self._user_index.get(
                    old_uid, set()
                ):
                    self._user_index[old_uid].discard(session_id)
                # Update
                created = unix_time()
                session["data"] = data
                session["created"] = created
                self._expiry_index.add((created + self.max_age, session_id))
                uid = self._user_id_for(data)
                if uid is not None:
                    self._user_index[uid].add(session_id)

    def delete(self, session_id: str):
        """Delete a session."""
        with self._lock:
            session = self._sessions.pop(session_id, None)
            if session is not None:
                self._expiry_index.discard(
                    (session["created"] + self.max_age, session_id)
                )
                uid = self._user_id_for(session["data"])
                if uid is not None:
                    self._user_index.get(uid, set()).discard(session_id)

    def cleanup(self):
        """Remove all expired sessions. O(log n + k) where k = expired count."""
        with self._lock:
            self._cleanup_locked()

    def _cleanup_locked(self):
        """Expiry sweep; caller must hold ``self._lock``."""
        now = unix_time()
        while self._expiry_index and self._expiry_index[0][0] <= now:
            expires_at, sid = self._expiry_index.pop(0)
            session = self._sessions.get(sid)
            if session is not None and session["created"] + self.max_age == expires_at:
                uid = self._user_id_for(session["data"])
                if uid is not None:
                    self._user_index.get(uid, set()).discard(sid)
                del self._sessions[sid]

    def count(self) -> int:
        """Count active sessions."""
        with self._lock:
            self._cleanup_locked()
            return len(self._sessions)

    def invalidate_for_user(self, user_id: UserID):
        """Invalidate all sessions for a user. O(k) where k = user's sessions."""
        with self._lock:
            sids = self._user_index.pop(user_id, set())
            for sid in sids:
                session = self._sessions.pop(sid, None)
                if session is not None:
                    self._expiry_index.discard((session["created"] + self.max_age, sid))

    def invalidate_by_hash(self, user_id: UserID, valid_hash: str):
        """Invalidate sessions where the session hash doesn't match.

        Uses user_id index for O(k) lookup instead of full-dict scan.
        """
        with self._lock:
            sids = list(self._user_index.get(user_id, set()))
            for sid in sids:
                session = self._sessions.get(sid)
                if session is not None:
                    if session["data"].get(_SESSION_HASH_KEY, "") != valid_hash:
                        self._remove_session(sid, session)

    def _remove_session(self, session_id: str, session: dict[str, SessionData | float]):
        """Remove a session from all indexes. Caller must hold ``self._lock``."""
        del self._sessions[session_id]
        self._expiry_index.discard((session["created"] + self.max_age, session_id))
        uid = self._user_id_for(session["data"])
        if uid is not None:
            self._user_index.get(uid, set()).discard(session_id)


# Default global session store
_store = InMemorySessionStore()


def is_safe_redirect_url(url: str) -> bool:
    """Validate that a redirect URL is safe (no open redirect).

    Only allows relative URLs that start with / and don't redirect to external hosts.
    Rejects: protocol-relative (//evil.com), absolute (http://evil.com),
    backslash tricks (/\\evil.com), data: URIs, javascript: URIs, and
    URLs with embedded credentials (user:pass@host).
    """
    if not url or not url.startswith("/"):
        return False
    # Reject any '//'-leading target. urlparse('//evil.com') reports
    # netloc='evil.com' (caught below), but urlparse('///evil.com') reports an
    # EMPTY netloc with path='/evil.com' — so the netloc check alone MISSES it,
    # while browsers/clients can still treat a '//'-leading Location as
    # cross-origin (protocol-relative). Reject the whole class up front (matches
    # Django's url_has_allowed_host_and_scheme).
    if url.startswith("//"):
        return False
    parsed = urlparse(url)
    # Reject if urlparse detects a scheme or netloc (covers http://, //host, etc.)
    if parsed.scheme or parsed.netloc:
        return False
    # Reject backslash after leading slash (browser normalization attack)
    return not (len(url) > 1 and url[1] == "\\")


def _request_user_id(request: Request | None) -> UserID | None:
    """Who to attribute an event to, or None when nobody is signed in.

    Every user type the framework puts on a request — User, SessionUser,
    AnonymousUser — exposes ``.id``, and the anonymous one's is None, so
    this reads the field directly rather than probing for it.
    """
    if request is None:
        return None
    user = request.user
    if user is None:
        return None
    return user.id


@dataclass(frozen=True, slots=True)
class IssuedSession:
    """A session :meth:`SessionAuth.issue_session` created: its id, and the
    signed value its cookie carries."""

    session_id: str
    cookie: str


@dataclass(slots=True)
class InProcessLoginLockout:
    """Failed-login timestamps per client address, in this process's memory.

    The brute-force lockout ``SessionAuth`` enforces by default.
    ``is_process_shared`` is False: each server process records only the
    failures it served, so under several processes a lockout allows that many
    times the configured guesses, and the doctor refuses it (see
    :mod:`hyperdjango.process_scope`); a deployment of several processes uses
    :class:`~hyperdjango.auth.db_sessions.DatabaseLoginLockout`.

    Every method is synchronous and has an ``a``-prefixed spelling with the
    same answer, so a login handler written against the asynchronous API runs
    over either lockout.
    """

    attempts: dict[str, list[float]] = dataclass_field(default_factory=dict)
    lock: threading.Lock = dataclass_field(default_factory=threading.Lock)
    record_count: int = 0
    is_process_shared: ClassVar[bool] = False
    #: Whether only the ``a``-prefixed methods exist.
    is_async: ClassVar[bool] = False

    def blocked(self, key: str, limit: int, window: float) -> bool:
        """Whether ``key`` has ``limit`` failures within the last ``window``."""
        cutoff = unix_time() - window
        with self.lock:
            attempts = self.attempts.get(key)
            if attempts is None:
                return False
            recent = [t for t in attempts if t > cutoff]
            self.attempts[key] = recent
            return len(recent) >= limit

    def record(self, key: str, window: float) -> None:
        """Record one failure for ``key``."""
        now = unix_time()
        with self.lock:
            # Bound memory: without this, a distributed brute-force from many
            # real addresses would grow the table without limit. Every
            # _LOGIN_SWEEP_INTERVAL records, drop the addresses whose most
            # recent attempt has aged out of the window — they can no longer
            # block, so they only waste memory. O(1) amortized per record.
            self.record_count += 1
            if self.record_count % _LOGIN_SWEEP_INTERVAL == 0:
                cutoff = now - window
                self.attempts = {
                    ip: ts
                    for ip, ts in self.attempts.items()
                    if ts and ts[-1] >= cutoff
                }
            self.attempts.setdefault(key, []).append(now)

    def admit(self, key: str, limit: int, window: float) -> bool:
        """Count THIS attempt for ``key`` before its credentials are checked.

        True when it is within ``limit`` for the window, False — and not
        counted — when ``limit`` attempts are already there. Checking and
        counting are one step under the lock, so concurrent guesses cannot all
        pass a check none of them has counted yet.
        """
        now = unix_time()
        cutoff = now - window
        with self.lock:
            recent = [t for t in self.attempts.get(key, ()) if t > cutoff]
            if len(recent) >= limit:
                self.attempts[key] = recent
                return False
            recent.append(now)
            self.attempts[key] = recent
            return True

    def clear(self, key: str) -> None:
        with self.lock:
            self.attempts.pop(key, None)

    async def ablocked(self, key: str, limit: int, window: float) -> bool:
        return self.blocked(key, limit, window)

    async def arecord(self, key: str, window: float) -> None:
        self.record(key, window)

    async def aadmit(self, key: str, limit: int, window: float) -> bool:
        return self.admit(key, limit, window)

    async def aclear(self, key: str) -> None:
        self.clear(key)


class LoginLockout(Protocol):
    """What ``SessionAuth`` needs from a lockout: the asynchronous half, and
    whether the state it decides from is shared between processes."""

    is_process_shared: bool
    is_async: bool

    async def ablocked(self, key: str, limit: int, window: float) -> bool: ...
    async def arecord(self, key: str, window: float) -> None: ...
    async def aadmit(self, key: str, limit: int, window: float) -> bool: ...
    async def aclear(self, key: str) -> None: ...


class SessionAuth(IdentityEstablisher):
    """Session authentication middleware.

    Reads a signed session cookie, validates it, and attaches
    the user data to request.user.

    Supports both sync (InMemorySessionStore) and async (DatabaseSessionStore)
    backends transparently.

    Declares the :class:`IdentityEstablisher` capability: this is what decides
    who the caller is, so everything that reads the caller — a rate limiter
    keyed per user, the flash-message store on ``request.session`` — has to be
    registered after it, and the platform refuses a stack that gets it backwards.

    Usage:
        # Keys from the deployment's settings (SESSION_SIGNING_KEYS, else
        # SECRET_KEY) — what an application should write:
        auth = SessionAuth.from_settings()
        app.use(auth)

        # With database backend:
        store = DatabaseSessionStore(db)
        app.use(SessionAuth.from_settings(store=store))
    """

    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        reason=(
            "No requirement: it reads the request's own cookie and establishes "
            "the identity that everything else orders itself against."
        )
    )

    def __init__(
        self,
        secret,
        cookie_name=None,
        store=None,
        cookie_httponly=None,
        cookie_samesite=None,
        get_user=None,
        verify_auth_hash=True,
        max_login_attempts: int = 10,
        login_lockout_seconds: int = 300,
        token_engine=None,
        db=None,
        login_lockout: LoginLockout | None = None,
        previous_secrets: tuple[str, ...] = (),
    ):
        if not secret:
            raise ValueError(
                "SessionAuth requires a non-empty secret: it is the signing "
                "material for every session cookie this application issues. "
                "Pass secret=get_setting('SESSION_SECRET'), and pass "
                "token_engine=TokenEngine(keys=[SigningKey(...), ...]) when "
                "you want to rotate keys without signing everyone out."
            )
        self.secret = secret
        # The session-auth-hash key, encoded once here and pinned: every
        # hash-verified request signs with it, and encoding ``secret`` per
        # request takes a reference on one shared string every worker reads.
        self._auth_hash_key = signing_key(secret)
        # The secrets a session auth hash was keyed by before a rotation, newest
        # first: a hash written under one of them still verifies, so rotating
        # the secret signs nobody out. Only a hash the current key does not
        # match reaches them.
        self._previous_auth_hash_keys: tuple[bytes, ...] = tuple(
            signing_key(previous) for previous in previous_secrets
        )
        # Optional DB handle enabling RBAC: when provided, a PermissionChecker is
        # installed on every request as request._perm_checker so `@require_permission`
        # works on this (secure, auth-hash-verified) path. Without db, permission
        # checks 403 with "Permission system not configured".
        self.db = db
        self._perm_checker = PermissionChecker(db) if db is not None else None
        # Session cookies are ALWAYS TokenEngine tokens: HMAC over an
        # XOR-obfuscated payload with a per-token salt, carrying the signing
        # key's version so a key can be rotated without invalidating every live
        # session. There used to be a second path — a bare sign_data() HMAC
        # taken whenever no engine was passed — and it is gone rather than
        # merely discouraged: a cookie signed that way carries no key version,
        # so an application on that path cannot rotate its signing key at all,
        # and nothing said so at boot. An application that does not name its
        # keys gets a one-key engine over `secret`, which is the same signing
        # material it was already using; naming keys explicitly is what buys
        # rotation.
        self.token_engine = token_engine or TokenEngine(
            keys=[SigningKey(secret=secret, version=1)]
        )
        self.cookie_name = (
            cookie_name
            if cookie_name is not None
            else get_setting("SESSION_COOKIE_NAME")
        )
        self.store = store or _store
        # Wire SESSION_COOKIE_AGE_SECONDS into the store's max_age when using the default store
        if store is None:
            cookie_age = get_setting("SESSION_COOKIE_AGE_SECONDS")
            self.store.max_age = cookie_age
        # Cookie-policy overrides: cookie_httponly / cookie_samesite default
        # None, meaning "defer to the SESSION_COOKIE_* conf setting"; an explicit
        # value wins. Whether the cookie is Secure has no per-instance override:
        # SESSION_COOKIE_SECURE alone decides it (see _cookie_policy).
        self.cookie_httponly = cookie_httponly
        self.cookie_samesite = cookie_samesite
        # Async callable: get_user(user_id) -> user_dict or None
        # Required for session auth hash verification (fetches current password_hash)
        self._get_user = get_user
        self.verify_auth_hash = verify_auth_hash
        # Brute force protection: per-IP login attempt tracking. In this
        # process's memory unless the application names a lockout every
        # process shares (DatabaseLoginLockout), which several server
        # processes need: each would otherwise allow its own set of guesses.
        self.max_login_attempts = max_login_attempts
        self.login_lockout_seconds = login_lockout_seconds
        self.login_lockout: InProcessLoginLockout | LoginLockout = (
            login_lockout if login_lockout is not None else InProcessLoginLockout()
        )
        # Set by OAuth2.set_session_auth() when this instance backs an OAuth2
        # flow; lets logout() evict the OAuth2 token store for the session.
        self._oauth = None
        # Ending a session everywhere: whatever store this instance serves from
        # is one of the stores a revocation must drop the user's rows out of.
        self._invalidation_hook = None
        self._register_invalidation_hook()
        # And the same store is where the auth epoch belongs when it is shared
        # between processes, so a change made by one app server reaches the
        # sessions the others are holding.
        self._epoch_authority = set_auth_epoch_store(self.store)
        # Both decide who a request is, from state that must be the same in
        # every server process: recorded for the doctor's cross-process check.
        install_authority(AuthorityRole.SESSION_STORE, self.store)
        if max_login_attempts > 0:
            install_authority(AuthorityRole.LOGIN_LOCKOUT, self.login_lockout)

    @classmethod
    def from_settings(
        cls,
        *,
        db: Database | None = None,
        store=None,
        get_user=None,
        cookie_name: str | None = None,
        verify_auth_hash: bool = True,
        max_login_attempts: int = 10,
        login_lockout_seconds: int = 300,
        login_lockout: LoginLockout | None = None,
    ) -> SessionAuth:
        """The application's session authentication, keyed by its settings.

        The one way an application builds its ``SessionAuth``. The cookie
        signing keys are :func:`~hyperdjango.signing.session_signing_keys` —
        one per secret in ``SESSION_SIGNING_KEYS`` (newest first), else
        ``SECRET_KEY``, each derived for session cookies alone — so a rotation
        is a settings change: prepend a secret, and a cookie signed under the
        previous one keeps verifying while that secret stays listed. The
        session auth hash is keyed the same way
        (:func:`~hyperdjango.signing.session_auth_hash_secrets`), and a hash
        written before a rotation still verifies. Outside DEBUG a missing or
        weak secret is refused by the setting's name before anything is
        built; a DEBUG process with none signs with a per-process secret.

        The cookie's name and its ``Secure``/``HttpOnly``/``SameSite``
        attributes come from the ``SESSION_COOKIE_*`` settings, as they do for
        every ``SessionAuth``. What an application still chooses is where
        sessions live (``store``), whether the RBAC checker is installed
        (``db``), and the login lockout.
        """
        auth_hash_secrets = session_auth_hash_secrets()
        return cls(
            secret=auth_hash_secrets[0],
            cookie_name=cookie_name,
            store=store,
            get_user=get_user,
            verify_auth_hash=verify_auth_hash,
            max_login_attempts=max_login_attempts,
            login_lockout_seconds=login_lockout_seconds,
            token_engine=TokenEngine(keys=session_signing_keys()),
            db=db,
            login_lockout=login_lockout,
            previous_secrets=tuple(auth_hash_secrets[1:]),
        )

    @property
    def _login_attempts(self) -> dict[str, list[float]]:
        """The lockout's per-address failure record (its lock guards it)."""
        return self.login_lockout.attempts

    @property
    def _login_attempts_lock(self) -> threading.Lock:
        return self.login_lockout.lock

    def _register_invalidation_hook(self) -> None:
        """Wire this instance's store into ``end_user_sessions``.

        Without this, an operator revoking access bumped the auth epoch but
        left the application's own live sessions in the store — only the admin
        panel registered its store. Registration is idempotent (the registry
        dedupes by identity, and a bound method of the same store compares
        equal), so building several SessionAuth instances over the shared
        default store registers one hook.

        It registers as a hook that ENDS sessions, so an authorization change
        does not reach it — that change re-materializes the session instead.

        A store with no ``invalidate_for_user`` is left alone: the epoch check
        below still refuses the session, so a third-party store that cannot
        enumerate a user's sessions degrades rather than failing.
        """
        # dynamic-attr: the session store is a plug-in point — any object with
        # get/create/update/delete is a valid store, so per-user invalidation is
        # a capability probe, not an attribute of a known type.
        hook = getattr(self.store, "invalidate_for_user", None)
        if hook is None:
            return
        self._invalidation_hook = hook
        # ends_session: this hook DELETES the user's rows, so it is called when
        # a caller means to end the sessions and never for an authorization
        # change the user did not make.
        register_session_invalidation_hook(hook, ends_session=True)

    def close(self) -> None:
        """Release process-wide registrations this instance made.

        Tests that build several applications in one process call this so a
        discarded SessionAuth's store stops being invalidated. Two instances
        sharing one store register the *same* bound method, which the registry
        holds once — so closing either unregisters it for both. Give each
        application its own store when both must stay armed.

        An instance whose store is still the epoch authority puts the epoch
        back in this process on the way out, so the next application does not
        inherit an authority pointed at a store nobody serves from. One whose
        authority another instance has since replaced leaves that one alone.
        """
        if self._invalidation_hook is not None:
            unregister_session_invalidation_hook(self._invalidation_hook)
            self._invalidation_hook = None
        if self._epoch_authority is not None:
            reset_auth_epoch_authority(only=self._epoch_authority)
            self._epoch_authority = None

    def _sign_session_id(self, session_id: str) -> str:
        """Sign a session ID for cookie storage.

        Always through the TokenEngine: salted, XOR-obfuscated, and carrying
        the key version that makes rotation possible.
        """
        return self.token_engine.encode_ref(session_id)

    def _verify_session_cookie(self, cookie: str) -> str | None:
        """Verify a session cookie and extract the session ID."""
        return self.token_engine.decode_ref(cookie)

    async def _store_get(self, session_id: str) -> SessionData | None:
        """Get session data — handles both sync and async stores."""
        result = self.store.get(session_id)
        if asyncio.iscoroutine(result) or asyncio.isfuture(result):
            return await result
        return result

    async def _store_create(self, data: SessionData) -> str:
        """Create session — handles both sync and async stores."""
        result = self.store.create(data)
        if asyncio.iscoroutine(result) or asyncio.isfuture(result):
            return await result
        return result

    async def _store_delete(self, session_id: str):
        """Delete session — handles both sync and async stores."""
        result = self.store.delete(session_id)
        if asyncio.iscoroutine(result) or asyncio.isfuture(result):
            await result

    async def _store_update(
        self, session_id: str, data: SessionData, flash: FlashChange | None = None
    ):
        """Update session data — handles both sync and async stores.

        ``flash`` is what the request did to the flash messages; the store
        merges it into the list it holds rather than taking ``data``'s copy.
        """
        result = self.store.update(session_id, data, flash)
        if asyncio.iscoroutine(result) or asyncio.isfuture(result):
            await result

    async def __call__(self, request, call_next):
        # Default to anonymous for both sync (request.user) and async
        # (await request.auser()) accessors. login()/logout() overwrite both.
        #
        # SECURITY: use an AnonymousUser() sentinel, never None. Any permission
        # class or guard that reads request.user.is_authenticated would
        # AttributeError on None — an error upstream code has historically
        # swallowed into an allow. A real AnonymousUser() guarantees
        # is_authenticated is False for unauthenticated requests.
        _set_auth_user(request, AnonymousUser())
        # Install the RBAC checker (if this instance was given a db) so
        # `@require_permission` can evaluate; None → those routes 403.
        request._perm_checker = self._perm_checker
        request.session_id = None
        # Empty session bridge by default — writes to request.session (e.g. flash
        # messages) mark it modified and get persisted after the response. A
        # request that never writes leaves modified=False, so the store is never
        # touched on the hot path.
        request.session = _SessionDict()

        # Track the outcome of the session lookup as a single small enum.
        # Bumped exactly once per request after the lookup completes — keeps
        # the metric path off the inner branches and avoids double-counting.
        outcome, session_id, data = await self.resolve(
            self.session_cookie(request.cookies)
        )
        if data is not None:
            # Expose the loaded session data via request.session so flash
            # messages and other session consumers see it.
            request.session = _SessionDict(data)
            request.session_id = session_id
            # Authenticate any real login session. A session that holds only
            # flash messages (anonymous) stays anonymous rather than appearing
            # logged in.
            if _is_user_session(data):
                _set_auth_user(request, SessionUser(data))
        _session_auth_total.inc_tuple((outcome,))
        # An invalidation is a security event, not just an auth outcome: a
        # forged cookie signature is somebody probing, and a session dropped
        # for a changed password or a changed authorization set is a decision
        # whose actor a security team will ask about later. `not_found` is
        # deliberately absent — an expired cookie is the routine case, it is
        # already counted above, and writing a row for it would let an
        # unauthenticated caller drive one insert per request.
        audit_event = _SESSION_AUDIT_EVENTS.get(outcome)
        if audit_event is not None:
            await arecord_auth_event(audit_event, request, detail=f"session {outcome}")

        response = await call_next(request)

        # Persist the session bridge if it was written to during the request.
        # Authenticated sessions update in place (cookie already valid); a
        # non-empty anonymous session (e.g. flash messages set before login) is
        # created on demand below so it survives the redirect. Runs BEFORE the
        # SESSION_SAVE_EVERY_REQUEST block so a freshly-created anonymous session
        # isn't cookie-set twice (session_id is still None during that block).
        needs_new_cookie = False
        session = request.session
        if isinstance(session, _SessionDict) and session.modified:
            if request.session_id is not None:
                await self._store_update(
                    request.session_id, dict(session), session.flash
                )
            elif session:
                new_id = await self._store_create(dict(session))
                request.session_id = new_id
                needs_new_cookie = True

        # SESSION_SAVE_EVERY_REQUEST: re-set the cookie on every request
        # to extend its lifetime (touch the expiry). A just-created anonymous
        # session (needs_new_cookie) also gets its cookie issued here — one path,
        # no duplicate Set-Cookie.
        save_every = get_setting("SESSION_SAVE_EVERY_REQUEST")
        if needs_new_cookie or (save_every and request.session_id is not None):
            signed = self._sign_session_id(request.session_id)
            self._cookie_policy().apply(response, signed)
            # Response varies on Cookie when we re-issue the session cookie
            # per request; without Vary: Cookie, shared caches may serve one
            # user's response to another.
            existing_vary = (
                response.headers.get("Vary") or response.headers.get("vary") or ""
            )
            # bounded: Vary is a RESPONSE header — one field name per header
            # this process decided the response varies on, never a client value
            tokens = [t.strip() for t in existing_vary.split(",") if t.strip()]
            # bounded: the field names of our own Vary header, read back
            if not any(t.lower() == "cookie" for t in tokens):
                tokens.append("Cookie")
                response.headers["Vary"] = ", ".join(tokens)

        return response

    async def resolve(
        self, cookie: str | None
    ) -> tuple[str, str | None, SessionData | None]:
        """What a session cookie authenticates as, right now.

        The ONE path from a cookie to a trusted session: the HTTP middleware
        calls it on every request, and the WebSocket upgrade calls it on every
        handshake, so a password change, a user's own authorization change and
        a policy change reach both the same way. Returns ``(outcome,
        session_id, data)``: ``data`` is None when the cookie does not stand
        for a session that may be served, and ``outcome`` is the reason, in the
        vocabulary of ``hyperdjango_session_auth_total``.

        In order: the cookie's signature; the session in the store; the
        password it was issued against (``verify_auth_hash``); and the
        authorization stamp — the user's epoch and the policy generation it was
        built under against the live pair (:func:`stale_authorization_stamp`).
        A stale stamp re-materializes the session from the database rather
        than ending it; it is dropped only when there is nothing to rebuild
        from or for. On a fresh session that last step is the user's cached
        epoch read and one integer comparison.
        """
        if not cookie:
            return "no_cookie", None, None
        session_id = self._verify_session_cookie(cookie)
        if not session_id:
            return "invalid_cookie", None, None
        data = await self._store_get(session_id)
        if not data:
            return "not_found", None, None
        # Whose session: served only when it records the platform account
        # source. One naming somebody without recording a source was not
        # written by login, and one recording any other source is no platform
        # account — everything below would read its id in hyper_users. Neither
        # is deleted; it is simply not served.
        kind = data.get(PRINCIPAL_SESSION_KEY)
        if kind is None:
            if _names_someone(data):
                return "unknown_principal", None, None
        elif kind != PLATFORM_SESSION_SOURCE:
            return "unknown_principal", None, None
        # Verify session auth hash if enabled and get_user is configured.
        # This catches password changes: the stored hash no longer matches the
        # current password_hash, so the session is invalidated.
        if self.verify_auth_hash and self._get_user and _SESSION_HASH_KEY in data:
            if not await self._verify_session_hash(data):
                await self._store_delete(session_id)
                return "hash_mismatch", None, None
        # Stale is not the same as revoked. Ending a session is what
        # end_user_sessions does; a moved stamp says the authorization set
        # MOVED, and the honest response to that is to recompute it, not to
        # sign out a person who did nothing.
        if _is_user_session(data):
            user_id = _session_user_id(data)
            stamp = await stale_authorization_stamp(data, user_id)
            if stamp is not None:
                rebuilt = await self._rebuild_stale_session(
                    session_id, data, user_id, stamp
                )
                if rebuilt is None:
                    await self._store_delete(session_id)
                    return "epoch_stale", None, None
                data = rebuilt
        return "ok", session_id, data

    def session_cookie(self, cookies: dict[str, str]) -> str | None:
        """This instance's session cookie out of a parsed cookie mapping.

        The cookie's name is ``cookie_name`` (``SESSION_COOKIE_NAME`` unless
        the instance was given one), read here and nowhere else: a WebSocket
        handshake and an HTTP request find the session under the same name,
        so renaming the cookie moves both. An empty value is no cookie.
        """
        return cookies.get(self.cookie_name) or None

    async def session_user(self, cookie: str | None) -> SessionUser | None:
        """The account a session cookie value signs in as, or None.

        :meth:`resolve`, then the identity gate the HTTP middleware applies: a
        session that names no account (flash, cart or wizard state) is
        anonymous and authenticates nobody. The WebSocket paths — the
        pre-upgrade guard, ``guard_websocket`` and ``ws_authenticated`` — all
        answer "who is this" through it. No cookie is nobody, with nothing
        resolved.
        """
        if not cookie:
            return None
        _outcome, _session_id, data = await self.resolve(cookie)
        if data is None or not _is_user_session(data):
            return None
        return SessionUser(data)

    async def _verify_session_hash(self, session_data: SessionData) -> bool:
        """Verify the session auth hash against the user's current password hash.

        Fetches the current user from DB to get the latest password_hash,
        then compares the stored session hash against the expected hash.
        Returns False if the password has changed (hash mismatch).
        """
        stored_hash = session_data.get(_SESSION_HASH_KEY, "")
        if not stored_hash:
            return True  # No hash stored (session predates auth-hash tracking) — allow through

        user_id = _session_user_id(session_data)
        if user_id is None:
            return True  # No user ID — can't verify, allow through

        current_user = self._get_user(user_id)
        if asyncio.iscoroutine(current_user) or asyncio.isfuture(current_user):
            current_user = await current_user

        if current_user is None:
            return False  # User deleted — invalidate session

        password_hash = (
            current_user.get("password_hash", "")
            if isinstance(current_user, dict)
            # dynamic-attr: _get_user is a caller-supplied callback; a non-dict return is an arbitrary user object whose password_hash attr is optional
            else getattr(current_user, "password_hash", "")
        )
        if verify_session_auth_hash_with_key(
            stored_hash, password_hash, self._auth_hash_key
        ):
            return True
        return any(
            verify_session_auth_hash_with_key(stored_hash, password_hash, key)
            for key in self._previous_auth_hash_keys
        )

    def _inject_session_hash(
        self, user_data: dict[str, str | int | None]
    ) -> dict[str, str | int | None]:
        """Inject session auth hash into user data before storing.

        If the user_data contains a password_hash field, compute the session
        auth hash and store it alongside the session data. On subsequent
        requests, this hash is verified against the current password_hash
        to detect password changes.
        """
        password_hash = user_data.get("password_hash", "")
        if password_hash:
            user_data[_SESSION_HASH_KEY] = session_auth_hash_with_key(
                password_hash, self._auth_hash_key
            )
            # Only the derived HMAC marker is needed on subsequent requests
            # (verification re-fetches the CURRENT password_hash from the DB via
            # _get_user). Don't persist the raw password hash in the session
            # store — that is credential material we have no reason to keep.
            user_data.pop("password_hash", None)
        return user_data

    async def _rebuild_stale_session(
        self,
        session_id: str,
        data: SessionData,
        user_id: UserID,
        stamp: AuthorizationStamp,
    ) -> SessionData | None:
        """Re-materialize a session whose authorization stamp is stale.

        A bump means the user's authorization set changed: a role granted or
        revoked, a membership added or removed, an organization suspended, an
        ownership transfer naming them. For the caller who made that change the
        write path re-issues their session on the response it already had in
        flight. For anybody ELSE the change touched there is no response to
        re-issue — the recipient of a transferred organization has no request
        running at the moment the transfer commits — and treating their next
        request as anonymous signed them out of a product they were using,
        because somebody else gave them something.

        So the session is rebuilt: the authorization set is recomputed from the
        database exactly as a login computes it, the application's own keys are
        carried across (:func:`carry_forward_session`), and the request
        continues as the user it always was, under the set that is now true.
        The rebuilt session is stamped with the live epoch and written back to
        the store, so this costs one rebuild per bump rather than one per
        request.

        Returns None — and the caller then drops the session — when there is
        nothing to rebuild from or nothing to rebuild for: no database, no user
        row any more, or a user the application has deactivated. Those are the
        cases where "signed out" is the correct answer, and a password change
        is not among them because the session-hash check above already caught
        it.

        Whether the account still exists is asked through ``get_user`` when
        the application supplied one, and otherwise of its ``hyper_users`` row:
        the row gone, or its ``is_active`` false, ends the session — which is
        what makes the admin's "deactivate" action land on an application that
        never wired a ``get_user``.

        A session that names no account id (an external OAuth2 principal, a
        username the platform holds no row for) has nothing derived to
        recompute: it is re-stamped and kept as it is.
        """
        if user_id is None:
            stamp.write(data)
            await self._store_update(session_id, data)
            return data
        db = self.db if self.db is not None else _default_db()
        if db is None:
            return None
        if not await self._account_still_permitted(user_id, db):
            return None
        try:
            rebuilt = await build_session_data(
                user_id, db, **carry_forward_session(data)
            )
        # blind-except: a rebuild that cannot complete must fall back to the
        # refusal this replaced, never to serving the stale authorization set
        # the bump invalidated. The cause is logged with its traceback.
        except Exception:
            _logger.opt(exception=True).warning(
                "session rebuild failed for user_id={uid}; treating the "
                "session as revoked",
                uid=user_id,
            )
            return None
        # Stamped with the pair this request READ — before the rebuild read the
        # rows — not with a fresh snapshot lookup: those can differ under a
        # shared store, and a rebuild that stamped the lower of the two would
        # be repeated on every subsequent request instead of once. A change
        # committing between the read and the rebuild leaves the stamp behind
        # the rows, which costs one more rebuild and never the reverse.
        stamp.write(rebuilt)
        # build_session_data hands back the account's CURRENT password hash,
        # as it does for a login: derive the session auth hash from it and drop
        # the raw hash, exactly as login() does, so the rebuilt session is
        # still revoked by the next password change and the store never holds
        # credential material.
        self._inject_session_hash(rebuilt)
        await self._store_update(session_id, rebuilt)
        return rebuilt

    async def _account_still_permitted(self, user_id: UserID, db: object) -> bool:
        """Whether this user may still hold a session at all.

        A rebuild recomputes what a user MAY DO; this asks the prior question,
        whether they may be signed in, and it is the only reason a stale epoch
        still ends a session. The application's ``get_user`` answers it when
        there is one. Otherwise the account's ``hyper_users`` row does: it must
        still exist (a row that is gone is an account that is gone), and its
        ``is_active`` — the admin deactivates an account by writing it — must
        be set.
        """
        if self._get_user is not None:
            current = await self._get_user(user_id)
            if current is None:
                return False
            # An application's get_user returns its own user shape; every user
            # type the platform defines answers is_active, and a plain mapping
            # is the documented alternative.
            return bool(
                current.get("is_active", True)
                if isinstance(current, dict)
                else current.is_active
            )
        row = (
            await User.objects.using(db).filter(pk=user_id).values("is_active").first()
        )
        return row is not None and bool(row["is_active"])

    def _stamp_source(self, user_data: SessionData) -> None:
        """Hold a session being logged in to the platform account source.

        Before anything is written: a session is keyed by ``id`` only (a
        ``user_id`` or ``pk`` key is refused by name), names somebody (an
        ``id`` or, for an account the platform holds no row for, a
        ``username``), and is recorded as a platform session. One that
        records any other source is refused by name: it was not built by
        ``build_session_data``, and every request after would read its id in
        ``hyper_users``.
        """
        _refuse_noncanonical_identity(user_data)
        if SESSION_ID_KEY not in user_data and "username" not in user_data:
            raise ValueError(
                f"login() needs a session that names an account: "
                f"{SESSION_ID_KEY!r} (or 'username' for an account the platform "
                f"holds no row for); build it with build_session_data"
            )
        kind = user_data.get(PRINCIPAL_SESSION_KEY)
        if kind is None:
            user_data[PRINCIPAL_SESSION_KEY] = PLATFORM_SESSION_SOURCE
        elif kind != PLATFORM_SESSION_SOURCE:
            raise ValueError(
                f"this session records account source {kind!r}; a session names "
                f"a platform account ({PLATFORM_SESSION_SOURCE!r}) — build it "
                f"with build_session_data and keep application account data in "
                f"a profile keyed by the platform user"
            )

    def _stamp_auth_epoch(
        self, user_data: dict[str, str | int | None]
    ) -> dict[str, str | int | None]:
        """Record the authorization stamp in the session being created.

        Every subsequent request compares the stamp to the live pair, so a
        change to the user's authorization or to the policy re-materializes
        this session on the request after. Sessions that carry no identity
        (flash state for an anonymous visitor) are left unstamped — there is
        nobody to re-materialize for.

        A session built by :func:`build_session_data` already carries the stamp
        it read BEFORE loading the authorization set, and that one is kept:
        stamping here, after the load, could stamp a change that committed in
        between onto a set that does not include it — and nothing would ever
        rebuild it. A hand-built session gets the stamp now.

        The synchronous read is deliberate: login is not an async-only entry
        point, and a snapshot of a shared epoch can only be too LOW, which
        costs one rebuild on a later request and never serves an authorization
        set a write has already replaced.
        """
        user_id = _session_user_id(user_data)
        if user_id is not None and _AUTH_EPOCH_KEY not in user_data:
            current_authorization_stamp(user_id).write(user_data)
        return user_data

    def _cookie_policy(self) -> CookiePolicy:
        """Resolve the session cookie's attributes from constructor + settings.

        ONE authority for every write of this cookie: ``login`` issues it
        through ``apply`` and ``logout`` expires it through ``clear``, so the
        clearing cookie always carries the Domain, Path, Secure, SameSite and
        HttpOnly the session cookie was stored with. A clear at any other
        scope would not address the stored cookie at all — the browser would
        keep the session credential and gain a second, empty one beside it.
        """
        expire_at_close = get_setting("SESSION_EXPIRE_AT_BROWSER_CLOSE")
        domain_setting = get_setting("SESSION_COOKIE_DOMAIN")
        path_setting = get_setting("SESSION_COOKIE_PATH")

        max_age = None if expire_at_close else self.store.max_age
        domain = domain_setting or None

        # Secure is the SESSION_COOKIE_SECURE setting and nothing else — it
        # defaults True, and an application serving plain HTTP in development
        # turns it off there. cookie_httponly / cookie_samesite: an explicit
        # constructor value wins, None (the default) uses the setting.
        secure = get_setting("SESSION_COOKIE_SECURE")
        httponly = (
            self.cookie_httponly
            if self.cookie_httponly is not None
            else get_setting("SESSION_COOKIE_HTTPONLY")
        )
        samesite = (
            self.cookie_samesite
            if self.cookie_samesite is not None
            else get_setting("SESSION_COOKIE_SAMESITE")
        )

        return CookiePolicy(
            name=self.cookie_name,
            max_age=max_age,
            path=path_setting,
            domain=domain,
            httponly=httponly,
            secure=secure,
            samesite=samesite,
        )

    def is_login_blocked(self, client_ip: str) -> bool:
        """Check if a client IP is blocked due to too many failed login attempts.

        Returns True if the IP has exceeded max_login_attempts within the
        login_lockout_seconds window.

        Usage in login handlers:
            if auth.is_login_blocked(request.client_ip):
                return Response.error(429, "Too many attempts")
        """
        if self.max_login_attempts <= 0:
            return False
        return self._sync_lockout("is_login_blocked").blocked(
            client_ip, self.max_login_attempts, self.login_lockout_seconds
        )

    def _sync_lockout(self, verb: str) -> InProcessLoginLockout:
        """The lockout, for a synchronous verb — refused for one whose state
        lives in the database, which only the ``a``-prefixed verbs reach."""
        lockout = self.login_lockout
        if lockout.is_async:
            # A synchronous answer from a database lockout would have to be
            # made up: refusing names the call that asks the store.
            raise RuntimeError(
                f"SessionAuth.{verb}() is synchronous and this lockout "
                f"({type(lockout).__name__}) keeps its counts in the database; "
                f"use await SessionAuth.a{verb}() instead."
            )
        return lockout

    async def ais_login_blocked(self, client_ip: str) -> bool:
        """:meth:`is_login_blocked`, answered by whichever lockout is installed."""
        if self.max_login_attempts <= 0:
            return False
        return await self.login_lockout.ablocked(
            client_ip, self.max_login_attempts, self.login_lockout_seconds
        )

    async def aadmit_login_attempt(self, client_ip: str) -> bool:
        """Count this login attempt BEFORE the credentials are checked.

        False means the address is locked out: refuse without verifying
        anything. True means it was counted; a successful login then calls
        :meth:`aclear_login_attempts`, and a failed one
        :meth:`arecord_failed_login` with ``counted=True`` (which audits it
        without counting it twice).

        Checking and counting are one step — one statement against a
        :class:`~hyperdjango.auth.db_sessions.DatabaseLoginLockout` — so N
        guesses racing a slow password verify cannot all pass a check none of
        them has counted yet, which is what ``is_login_blocked`` followed by
        ``record_failed_login`` allows.
        """
        if self.max_login_attempts <= 0:
            return True
        return await self.login_lockout.aadmit(
            client_ip, self.max_login_attempts, self.login_lockout_seconds
        )

    async def arecord_failed_login(
        self,
        client_ip: str,
        *,
        request: Request | None = None,
        user_id: int | None = None,
        detail: str | None = None,
        counted: bool = False,
    ) -> None:
        """:meth:`record_failed_login`, recorded by whichever lockout is
        installed. ``counted`` says :meth:`aadmit_login_attempt` already
        counted this attempt, so only the audit event is written."""
        if not counted and self.max_login_attempts > 0:
            await self.login_lockout.arecord(client_ip, self.login_lockout_seconds)
        await arecord_auth_event(
            SecurityEvent.LOGIN_FAILED,
            request,
            user_id=user_id,
            ip=client_ip,
            detail=detail,
        )

    async def aclear_login_attempts(self, client_ip: str) -> None:
        """:meth:`clear_login_attempts`, cleared in whichever lockout is installed."""
        await self.login_lockout.aclear(client_ip)

    def record_failed_login(
        self,
        client_ip: str,
        *,
        request: Request | None = None,
        user_id: int | None = None,
        detail: str | None = None,
    ) -> None:
        """Record a failed login attempt for the given client IP.

        Called after credential verification fails. Tracks timestamps
        to enforce the rate limit window, counts the failure, and writes an
        audit row when an audit log is configured.

        Pass ``request`` when the caller has one: the row then carries the
        path and user agent as well as the address, which is what turns a
        count of failures into an attributable sweep.

        Usage in login handlers:
            if not verify_password(password, user.password_hash):
                auth.record_failed_login(request.client_ip, request=request)
                return Response.error(401, "Invalid credentials")
        """
        self._sync_lockout("record_failed_login").record(
            client_ip, self.login_lockout_seconds
        )
        # The failed credential check is the single event a security team asks
        # about first, and it was recorded nowhere: this method tracked the
        # attempt only to decide lockout, then forgot it. Counting outside the
        # lock keeps the emission off the contended path.
        record_auth_event(
            SecurityEvent.LOGIN_FAILED,
            request,
            user_id=user_id,
            ip=client_ip,
            detail=detail,
        )

    def clear_login_attempts(self, client_ip: str) -> None:
        """Clear failed login attempts for a client IP after successful login."""
        self._sync_lockout("clear_login_attempts").clear(client_ip)

    def login(
        self, response: Response, user_data: SessionData, request: Request | None = None
    ) -> str:
        """Create a session and set the cookie on the response.

        Prevents session fixation by rotating ONLY the session presented in
        this request's cookie (an anonymous or attacker-planted id must not
        survive the anon→authenticated upgrade). The user's other sessions —
        a phone, another browser — are untouched, so multi-location login keeps
        working; enforcing single-point-of-login is a per-application concern,
        not a framework default. Stores a session auth hash derived from the
        user's password_hash — if the password changes, this hash becomes
        invalid and the session is silently revoked.

        Cookie attributes are controlled by conf settings:
        - SESSION_COOKIE_DOMAIN: cookie domain scope
        - SESSION_COOKIE_PATH: cookie path scope
        - SESSION_EXPIRE_AT_BROWSER_CLOSE: if True, omit max-age (session cookie)

        Note: For async stores (DatabaseSessionStore), use login_async() instead.
        This method works with sync stores (InMemorySessionStore).
        """
        self._stamp_source(user_data)
        # Session fixation prevention: invalidate old session
        if request is not None:
            old_cookie = self.session_cookie(request.cookies)
            if old_cookie:
                old_id = self._verify_session_cookie(old_cookie)
                if old_id:
                    self.store.delete(old_id)

        self._inject_session_hash(user_data)
        self._stamp_auth_epoch(user_data)
        session_id = self.store.create(user_data)
        signed = self._sign_session_id(session_id)
        self._cookie_policy().apply(response, signed)
        # Reflect the just-logged-in user on the request for both sync
        # (request.user) and async (await request.auser()) consumers.
        if request is not None:
            _set_auth_user(request, SessionUser(user_data))
            request.session_id = session_id
            # Rebind the session bridge to the fresh session data so a flash
            # message added after login() is merged with the login data rather
            # than overwriting it. modified=False → not re-persisted unless
            # further mutated.
            request.session = _SessionDict(user_data)
        user_id = _session_user_id(user_data)
        record_auth_event(SecurityEvent.LOGIN_SUCCESS, request, user_id=user_id)
        # A separate event from the login, because a session is created by
        # more than a login — a rotation, an impersonation, a device
        # enrolment — and "how many live sessions did this account gain" is a
        # different question from "how many times did it sign in".
        record_auth_event(SecurityEvent.SESSION_CREATED, request, user_id=user_id)
        return session_id

    async def login_async(
        self, response: Response, user_data: SessionData, request: Request | None = None
    ) -> str:
        """Async version of login() — works with both sync and async stores.

        Rotates ONLY the session presented in this request's cookie (see
        login()); the user's other sessions survive, so multi-location login
        keeps working. Stores a session auth hash derived from the user's
        password_hash. Cookie attributes are controlled by the same conf
        settings as login().

        :meth:`issue_session` followed by :meth:`set_session_cookie`: the two
        halves are separate for a caller that decides the response only after
        the session exists (``hyperdjango.auth.signin``).
        """
        issued = await self.issue_session(user_data, request)
        self.set_session_cookie(response, issued)
        return issued.session_id

    async def issue_session(
        self, user_data: SessionData, request: Request | None = None
    ) -> IssuedSession:
        """Create a session for ``user_data``, without touching a response.

        Everything :meth:`login_async` does except write the cookie: the
        session presented in this request's cookie is deleted (fixation), the
        session auth hash and the authorization stamp are written, the request
        is reflected as the signed-in user, and ``LOGIN_SUCCESS`` and
        ``SESSION_CREATED`` are recorded. The returned record carries the new
        id and the signed cookie value :meth:`set_session_cookie` writes.
        """
        self._stamp_source(user_data)
        if request is not None:
            old_cookie = self.session_cookie(request.cookies)
            if old_cookie:
                old_id = self._verify_session_cookie(old_cookie)
                if old_id:
                    await self._store_delete(old_id)

        self._inject_session_hash(user_data)
        self._stamp_auth_epoch(user_data)
        session_id = await self._store_create(user_data)
        signed = self._sign_session_id(session_id)
        # Reflect the just-logged-in user on the request for both sync
        # (request.user) and async (await request.auser()) consumers.
        if request is not None:
            _set_auth_user(request, SessionUser(user_data))
            request.session_id = session_id
            # Rebind the session bridge to the fresh session data (see login()).
            request.session = _SessionDict(user_data)
        user_id = _session_user_id(user_data)
        await arecord_auth_event(SecurityEvent.LOGIN_SUCCESS, request, user_id=user_id)
        # See login(): the session's creation is its own event.
        await arecord_auth_event(
            SecurityEvent.SESSION_CREATED, request, user_id=user_id
        )
        return IssuedSession(session_id=session_id, cookie=signed)

    def set_session_cookie(self, response: Response, issued: IssuedSession) -> None:
        """Write ``issued``'s cookie on ``response`` under this instance's
        cookie policy (the one :meth:`logout_async` clears at)."""
        self._cookie_policy().apply(response, issued.cookie)

    def clear_session_cookie(self, response: Response) -> None:
        """Expire the session cookie on ``response`` at the scope it was set."""
        self._cookie_policy().clear(response)

    def logout(
        self, response: Response, session_id: str, request: Request | None = None
    ):
        """Destroy a session and clear the cookie.

        For async stores, use logout_async() instead.
        """
        # Read the identity BEFORE the request user is reset: afterwards there
        # is no longer anyone to name in the audit row.
        user_id = _request_user_id(request)
        self.store.delete(session_id)
        if self._oauth is not None:
            self._oauth.clear_tokens(session_id)
        self._cookie_policy().clear(response)
        # Reset the request user to anonymous for both sync and async accessors.
        if request is not None:
            _set_auth_user(request, AnonymousUser())
            request.session_id = None
            # Drop the session bridge so stale data isn't re-persisted post-logout.
            request.session = _SessionDict()
        record_auth_event(SecurityEvent.LOGOUT, request, user_id=user_id)

    async def logout_async(
        self, response: Response, session_id: str, request: Request | None = None
    ):
        """Async version of logout(): :meth:`end_session` then
        :meth:`clear_session_cookie`."""
        await self.end_session(session_id, request)
        self.clear_session_cookie(response)

    async def end_session(
        self, session_id: str, request: Request | None = None
    ) -> None:
        """Destroy one session, without touching a response.

        The request (when given) becomes anonymous and ``LOGOUT`` is recorded
        against the account it was signed in as.
        """
        # Read the identity before it is reset (see logout()).
        user_id = _request_user_id(request)
        await self._store_delete(session_id)
        if self._oauth is not None:
            self._oauth.clear_tokens(session_id)
        # Reset the request user to anonymous for both sync and async accessors.
        if request is not None:
            _set_auth_user(request, AnonymousUser())
            request.session_id = None
            # Drop the session bridge so stale data isn't re-persisted post-logout.
            request.session = _SessionDict()
        await arecord_auth_event(SecurityEvent.LOGOUT, request, user_id=user_id)

    def session_user_id(self, request: Request) -> UserID | None:
        """The account the request's session authenticates as, or None.

        None when the request carries no session this instance served.
        """
        if request.session_id is None or request.session is None:
            return None
        return _session_user_id(request.session)

    async def reissue_session(
        self, request: Request, response: Response, password_hash: str
    ) -> str:
        """Carry the request's session across a password change, under a new id.

        The session that made the change is the one a password change keeps.
        It is written back as a NEW session — the id rotates, as it does at
        login, so an id captured before the change stands for nothing after it
        — holding the same data with the session auth hash of the new
        password, and its cookie is set on ``response``. The old id is
        deleted whether or not the change's session ending already took it.

        The authorization stamp is carried as it was: when the change raised
        the user's epoch, the next request finds the stamp behind and rebuilds
        the authorization set once, which is the one freshness decision every
        session goes through.
        """
        old_id = request.session_id
        data = dict(request.session)
        self._stamp_source(data)
        data[_SESSION_HASH_KEY] = session_auth_hash_with_key(
            password_hash, self._auth_hash_key
        )
        if old_id is not None:
            await self._store_delete(old_id)
        session_id = await self._store_create(data)
        self._cookie_policy().apply(response, self._sign_session_id(session_id))
        request.session_id = session_id
        request.session = _SessionDict(data)
        if _is_user_session(data):
            _set_auth_user(request, SessionUser(data))
        await arecord_auth_event(
            SecurityEvent.SESSION_CREATED,
            request,
            user_id=_session_user_id(data),
            detail="kept across a password change",
        )
        return session_id

    def get_login_redirect_url(self) -> str:
        """Return the URL to redirect to after successful login.

        Reads LOGIN_REDIRECT_URL from conf settings.
        """
        return get_setting("LOGIN_REDIRECT_URL")

    def get_logout_redirect_url(self) -> str:
        """Return the URL to redirect to after logout.

        Reads LOGOUT_REDIRECT_URL from conf settings.
        """
        return get_setting("LOGOUT_REDIRECT_URL")

    def _post_login_url(self, request: Request) -> str:
        """Where a sign-in sends the browser: the request's ``?next=`` when it
        is a same-site path (``is_safe_redirect_url`` — never another host, a
        protocol-relative ``//host`` or a scheme), else LOGIN_REDIRECT_URL."""
        next_url = request.GET.get("next", "")
        if is_safe_redirect_url(next_url):
            return next_url
        return self.get_login_redirect_url()

    def login_and_redirect(self, user_data: SessionData, request: Request) -> Response:
        """Create a session and return the 303 that follows the sign-in.

        The response carries the session cookie and sends the browser to the
        request's ``?next=`` when it is a same-site path, else to
        LOGIN_REDIRECT_URL — a 303, so the form POST that signed in is not
        replayed at the target. For async stores use
        :meth:`login_async_and_redirect`.
        """
        response = Response.redirect(self._post_login_url(request), status=303)
        self.login(response, user_data, request)
        return response

    async def login_async_and_redirect(
        self, user_data: SessionData, request: Request
    ) -> Response:
        """Async version of :meth:`login_and_redirect`."""
        response = Response.redirect(self._post_login_url(request), status=303)
        await self.login_async(response, user_data, request)
        return response

    def logout_and_redirect(self, session_id: str) -> Response:
        """Destroy the session and return a redirect to LOGOUT_REDIRECT_URL.

        For async stores, use logout_async_and_redirect() instead.
        """
        redirect_url = self.get_logout_redirect_url()
        resp = Response.redirect(redirect_url)
        self.logout(resp, session_id)
        return resp

    async def logout_async_and_redirect(self, session_id: str) -> Response:
        """Async version of logout_and_redirect()."""
        redirect_url = self.get_logout_redirect_url()
        resp = Response.redirect(redirect_url)
        await self.logout_async(resp, session_id)
        return resp


class _SessionPermUser:
    """Minimal user shim exposing only the primary key.

    ``PermissionChecker._get_all_permissions`` resolves a user's permissions
    from a user object (via ``id``/``pk``) and memoizes them on that object.
    ``build_session_data`` only has a bare ``user_id``, so this thin carrier
    gives the checker the pk it needs — plus a ``__dict__`` for its
    request-lifetime cache — without materializing a full ``User`` row.
    """

    def __init__(self, user_id: object) -> None:
        self.id = user_id
        self.pk = user_id


async def build_session_data(
    user_id: int,
    db: object | None,
    *,
    groups: list[str] | None = None,
    **extra: object,
) -> dict[str, object]:
    """Build a complete session dict with RBAC groups for ``auth.login()``.

    ``user_id`` is a platform account (``hyper_users``): the groups,
    permissions and field access come from the RBAC tables, the session
    enrichers (organization membership) run, ``is_staff`` and ``is_superuser``
    are derived from the groups, and the password hash the session auth hash
    derives from is read from the account's row. The session records the
    platform account source, which is what marks it as built by a sign-in.

    Args:
        user_id: The account's ``hyper_users`` primary key.
        db: Database instance for RBAC queries, or None when no RBAC backend is
            configured (groups fall back to [] and field_access to {}).
        groups: Optional pre-computed groups list (skips the RBAC query).
        **extra: Additional session fields (username, role, etc.).

    Returns:
        Complete session dict ready for ``auth.login(response, session_data)``.

    Usage::

        from hyperdjango.auth.sessions import build_session_data

        session = await build_session_data(user.id, db, username=user.username)
        auth.login(resp, session, request)
    """
    _refuse_noncanonical_identity(extra)
    if SESSION_ID_KEY in extra and extra[SESSION_ID_KEY] != user_id:
        raise ValueError(
            f"build_session_data({user_id!r}) was handed {SESSION_ID_KEY}="
            f"{extra[SESSION_ID_KEY]!r}: a session names the account it was "
            f"built for"
        )
    # The stamp is read BEFORE any authorization state: a change committing
    # while this runs then leaves the session stamped behind what it read,
    # which costs one rebuild, rather than stamped past it, which nothing would
    # ever correct.
    stamp = await live_authorization_stamp(user_id)
    if groups is None:
        # Fetch RBAC group names via PermissionChecker (uses ORM, not raw SQL)
        checker = PermissionChecker(db)
        try:
            groups = await checker.get_user_group_names(user_id)
        # A group load that fails is a login that cannot be authorised, so it
        # is a login that does not happen. Falling back to empty groups was
        # argued as failing closed, and it does deny — but it denies for the
        # WHOLE LIFETIME of a session the user was handed anyway, silently.
        # The RBAC store hiccups for thirty seconds and every user who signs in
        # during that window gets a privilege-less session that stays wrong
        # until they notice and sign in again; the symptom is "some users can
        # do nothing, others are fine, and logging out and back in fixes it",
        # with nothing in any log or metric pointing at the RBAC load. Raising
        # refuses the login while the cause is still in front of the operator,
        # which is what the sibling field_access load below already does, for
        # the same reason. The event is recorded first so the refusal leaves a
        # record even if the caller swallows the exception.
        except Exception as exc:
            await arecord_auth_event(
                SecurityEvent.LOGIN_FAILED,
                user_id=user_id,
                detail=f"RBAC group load failed: {exc}",
            )
            raise

    # Fetch field-level permissions for session cache (superusers bypass all).
    #
    # SECURITY: do NOT swallow an RBAC-load error here. A transient DB/RBAC
    # failure during login must not cache a known-incomplete field-access map.
    # Require.field_access now fails CLOSED (an absent/unknown field defaults to
    # the most restrictive level), so a half-loaded map would silently over-DENY
    # and lock the user out of fields they legitimately have. We therefore let
    # the error propagate and abort the login rather than persisting a partial
    # map for the whole session. (The sibling groups=[] fallback is safe because
    # empty groups already fail CLOSED — no privileges.)
    #
    # When ``db is None`` there is no RBAC backend to consult (Django-style
    # apps that don't use field-level RBAC, or callers that pass pre-computed
    # groups without a pool). That is a well-defined "no field-level
    # restrictions configured" state — leave field_access empty rather than
    # dereferencing a None db. This does NOT weaken the fail-closed contract:
    # a db that IS provided still lets any load error propagate below.
    field_access: dict[str, dict[str, str]] = {}
    if db is not None and "superuser" not in groups:
        fa_checker = PermissionChecker(db)
        field_access = await fa_checker.get_all_field_access(user_id)

    # Cache RBAC permission codenames so Require.permission() resolves O(1) at
    # request time (no per-request DB query) — consistent with how ``groups``
    # and ``field_access`` are resolved once here at login. WITHOUT this the
    # session ``permissions`` key was never populated, so SessionUser.has_perm()
    # always saw an empty frozenset and Require.permission() denied EVERY
    # legitimate permission-holder (superuser-only fail-closed over-deny).
    #
    # SessionUser.has_perm() does an EXACT-match lookup against this set, while
    # the RBAC store keys permissions as "<model>.<codename>". We therefore
    # cache BOTH forms: the fully-qualified "model.codename" AND the bare
    # "codename". A bare codename matches any model that grants it — exactly the
    # any-model semantics PermissionChecker.has_perm() already applies to an
    # unscoped codename — so this invents no authority and weakens no scoping (a
    # caller scopes a check by passing "model.codename" to Require.permission()).
    #
    # Superusers are skipped (has_perm grants via the "superuser" group), and
    # with no RBAC backend (db is None) there is nothing to load — both leave
    # the set empty, mirroring the field_access block above. As with
    # field_access, a load error is deliberately NOT swallowed: it propagates
    # and aborts login rather than caching a known-incomplete permission set
    # that would silently over-DENY for the whole session lifetime.
    permissions: list[str] = []
    if db is not None and "superuser" not in groups:
        perm_checker = PermissionChecker(db)
        # The checker's effective set is the single source of truth for a
        # user's full permission set (direct + inherited group perms via the
        # recursive CTE), in the two forms every materialized set carries.
        permissions = await perm_checker.effective_permission_names(
            _SessionPermUser(user_id)
        )

    session: dict[str, object] = {
        "id": user_id,
        # A JSON session store holds JSON's own values only and reads a list
        # back, so a caller's set, frozenset or tuple of names is written as the
        # sorted list it would read back as — never refused at the store, and
        # never a different container in memory than in the database.
        # bounded: the user's group memberships — RBAC rows, or the list the
        # caller passed as groups= after reading them — which the session
        # already carries at this size; the sorted copy adds no growth.
        "groups": sorted(groups),
        "permissions": permissions,
        "is_staff": "staff" in groups,
        "is_superuser": "superuser" in groups,
        "field_access": field_access,
    }
    session.update(extra)

    # Opt-in enrichment (organizations materialize membership here). Runs after
    # groups, permissions and field access so an enricher can build on the
    # finished core session, and before the password_hash seeding below so the
    # raw hash is never visible to a third-party callable.
    #
    # SECURITY: an enricher error is deliberately NOT swallowed, for the same
    # reason the field_access and permissions loads are not. The state an
    # enricher writes is authorization state that the request path then trusts
    # without a database read; a half-materialized membership set would silently
    # under- or over-scope every request for the session's whole lifetime.
    # Aborting the login is the fail-closed outcome.
    for enrich in _SESSION_ENRICHERS.snapshot().values():
        await enrich(user_id, db, session)
    # Written after the enrichers, from the stamp read before any of the loads
    # above: its organizations' part covers the organizations the session now
    # carries, which only exist once the organization layer has materialized
    # them.
    stamp.write(session)

    session[PRINCIPAL_SESSION_KEY] = PLATFORM_SESSION_SOURCE
    await _seed_password_hash(session, user_id, db)
    return session


async def _seed_password_hash(
    session: dict[str, object],
    user_id: int,
    db: object | None,
) -> None:
    """Put the account's current password hash into the session being built.

    Password-change session revocation: SessionAuth.login()/_inject_session_hash
    derive the ``_session_auth_hash`` marker (an HMAC of the password hash)
    from it and drop the raw hash before the session is persisted — only the
    derived marker survives in the store.

    Best-effort: if the hash can't be loaded (no db, no row, a transient error)
    the session is still valid, it just won't
    auto-revoke on a password change. A caller that already supplied
    password_hash is respected as-is.
    """
    if "password_hash" in session or db is None:
        return
    try:
        row = (
            await User.objects.using(db)
            .filter(pk=user_id)
            .values("password_hash")
            .first()
        )
        if row is not None and row["password_hash"]:
            session["password_hash"] = row["password_hash"]
    # The password_hash only seeds the optional password-change session-
    # revocation marker; the session is still fully valid without it.
    # blind-except: best-effort — a load failure only disables password-change auto-revocation, never breaks login.
    except Exception:
        _logger.opt(exception=True).debug(
            "build_session_data: could not load password_hash for session "
            "auth-hash (user_id={user_id}); password-change revocation "
            "disabled for this session",
            user_id=user_id,
        )
