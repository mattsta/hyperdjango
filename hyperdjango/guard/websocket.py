"""
HyperGuard @guard_websocket() — declarative protection for WebSocket handlers.

WebSocket connections don't go through HTTP middleware, so the handshake's
session cookie is resolved here -- by the one cookie parser and under
``SessionAuth.cookie_name`` (``SESSION_COOKIE_NAME``), through
``SessionAuth.session_user``, exactly as an HTTP request is. @guard_websocket()
handles authentication and evaluates the full Require.* chain before the
handler runs.

Usage:
    from hyperdjango.guard import guard_websocket, Require

    @app.websocket("/ws/chat")
    @guard_websocket(
        auth,  # SessionAuth instance
        Require.authenticated(),
        Require.not_banned(),
    )
    async def chat(ws):
        user = ws.user        # The authenticated SessionUser
        guard = ws.guard      # GuardContext
        ...

On denial:
    - Accepts the WebSocket (required by ASGI protocol before close)
    - Sends the error frame: {"type": "error", "detail": "..."} (channels.error_frame)
    - Closes with code: 4001 (auth), 4003 (forbidden), 4004 (not found)
"""

import asyncio
import functools
from collections.abc import Callable
from dataclasses import dataclass, field

from hyperdjango.auth.key_auth import KeyPrincipal, SignedKeyAuth
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.user import SessionUser
from hyperdjango.channels import error_frame
from hyperdjango.exceptions import HTTPException
from hyperdjango.guard.evaluator import _RedirectDenial, evaluate_guard
from hyperdjango.guard.types import GuardRequirement, GuardSpec
from hyperdjango.websocket import (
    UPGRADE_DENY_CLOSE_CODES,
    UPGRADE_DENY_STATUSES,
    UPGRADE_FAIL_CLOSED_STATUS,
    UpgradeAdmission,
    WebSocket,
    WebSocketUpgradeGuard,
    ZigWebSocket,
    handshake_cookies,
    is_ws_origin_allowed,
    is_ws_origin_allowed_headers,
)


@dataclass(frozen=True)
class _WSRequest:
    """Lightweight request-like object for guard evaluation over WebSocket.

    Carries the authenticated user and path/method info extracted from the
    WebSocket connection. Guard requirement evaluators access request.user,
    request.path, request.method, and request.path_params — this provides all
    of them.

    ``user`` is what the handshake's session authentication produced: a
    ``SessionUser``, or None when there was no session. It was annotated as a
    dict, which is the one thing it is never — and the one thing the guard
    cannot evaluate.
    """

    user: SessionUser | KeyPrincipal | None
    path: str
    method: str = "WEBSOCKET"
    path_params: dict[str, str] = field(default_factory=dict)
    #: Whether a key the handshake presented was accepted by one of the
    #: guard's identity establishers (``Require.api_key()`` reads it).
    api_key_valid: bool = False
    # Parity with Request: a requirement that reads request.api_principal must
    # find the attribute here too: what an identity establisher set from the
    # handshake's key (an organization key's), else None.
    api_principal: object | None = None


async def _authenticate_headers(
    headers: dict[str, str], session_auth: SessionAuth
) -> SessionUser | None:
    """Authenticate from a raw handshake header mapping.

    The Cookie header is read by the one cookie parser
    (:func:`hyperdjango.websocket.handshake_cookies`, what ``ws.cookies`` and
    ``Request.cookies`` read through), the session cookie is found under
    ``session_auth``'s name, and :meth:`SessionAuth.session_user` answers --
    the same resolution every HTTP request goes through, so a changed password
    ends the socket's session and a moved user epoch or policy generation
    re-materializes it before the requirement chain reads it. Expressed over
    headers rather than a WebSocket object so one implementation serves both
    the post-accept decorator and the pre-upgrade guard, where no connection
    exists yet.
    """
    cookie = session_auth.session_cookie(handshake_cookies(headers))
    return await session_auth.session_user(cookie)


async def _authenticate_ws(
    ws: WebSocket | ZigWebSocket, session_auth: SessionAuth
) -> SessionUser | None:
    """Authenticate a live WebSocket connection from its session cookie
    (``ws.cookies``: the same parser, read once per connection)."""
    return await session_auth.session_user(session_auth.session_cookie(ws.cookies))


@dataclass(slots=True)
class _HandshakeRequest:
    """The handshake as an identity establisher reads a request: its headers
    (the key it presents), its path, and the slots an accepted key fills --
    ``user``, ``api_key_valid``, ``api_principal``. ``client_ip`` is what a
    refusal's security-log row records; the pre-upgrade guard is handed no
    peer address, so it is None."""

    headers: dict[str, str]
    path: str
    user: SessionUser | KeyPrincipal | None = None
    api_key_valid: bool = False
    api_principal: object | None = None
    client_ip: str | None = None
    method: str = "WEBSOCKET"


async def _admit_unchanged(request: _HandshakeRequest) -> None:
    """The ``call_next`` an identity establisher is handed at the handshake:
    nothing runs after it, the request it filled is what is read."""
    return None


async def _key_principal(
    headers: dict[str, str], path: str, identities: tuple[SignedKeyAuth, ...]
) -> _HandshakeRequest | None:
    """The handshake run through ``identities`` -- the application's key
    middlewares, as an HTTP request passes them -- or None when it presents
    no key any of them reads. A key one of them refuses (forged, unknown,
    revoked, expired, an inactive owner) raises its 401: a presented key
    never reads as anonymous."""
    for identity in identities:
        handshake = _HandshakeRequest(headers=headers, path=path)
        await identity(handshake, _admit_unchanged)
        if handshake.api_key_valid:
            return handshake
    return None


@dataclass(frozen=True, slots=True)
class HandshakeIdentity:
    """Who a live socket's handshake names NOW: its session cookie through
    ``SessionAuth.resolve`` (an ended session, a changed password, a moved
    epoch or policy generation answered as on HTTP), else the API key it
    presented through ``identities`` (a revoked or expired key, or an owner
    no longer active, is no one).

    The upgrade guard decides once, before the 101; a socket then lives for
    as long as its client keeps it. A handler that acts for the account
    later — an operator verb on a long-open dashboard — asks this again
    (:meth:`principal`) instead of trusting the account the handshake had,
    so a revocation reaches an open socket on its next action."""

    session_auth: SessionAuth | None
    identities: tuple[SignedKeyAuth, ...] = ()

    async def principal(
        self, headers: dict[str, str], path: str
    ) -> SessionUser | KeyPrincipal | None:
        """The account ``headers`` (a socket's handshake headers) name now,
        or None when they name nobody any longer."""
        if self.session_auth is not None:
            user = await _authenticate_headers(headers, self.session_auth)
            if user is not None:
                return user
        if not self.identities:
            return None
        try:
            keyed = await _key_principal(headers, path, self.identities)
        except HTTPException:
            return None
        return None if keyed is None else keyed.user


async def _evaluate_upgrade(
    path: str,
    headers: dict[str, str],
    path_params: dict[str, str],
    session_auth: SessionAuth | None,
    spec: GuardSpec,
    identities: tuple[SignedKeyAuth, ...] = (),
) -> int | UpgradeAdmission:
    """Origin policy, session auth and the requirement chain, as one decision.

    An admission names the user the session resolved to -- or, with no
    session, the principal a presented API key resolved to through
    ``identities`` -- so the connection is handed the same answer the
    requirement chain was evaluated against.
    """
    if not is_ws_origin_allowed_headers(headers):
        return UPGRADE_FAIL_CLOSED_STATUS
    user: SessionUser | KeyPrincipal | None = (
        await _authenticate_headers(headers, session_auth) if session_auth else None
    )
    api_key_valid = False
    api_principal: object | None = None
    if user is None and identities:
        try:
            keyed = await _key_principal(headers, path, identities)
        except HTTPException as exc:
            return (
                exc.status_code
                if exc.status_code in UPGRADE_DENY_STATUSES
                else UPGRADE_FAIL_CLOSED_STATUS
            )
        if keyed is not None:
            user = keyed.user
            api_key_valid = True
            api_principal = keyed.api_principal
    try:
        await evaluate_guard(
            _WSRequest(
                user=user,
                path=path,
                path_params=path_params,
                api_key_valid=api_key_valid,
                api_principal=api_principal,
            ),
            spec,
        )
    except _RedirectDenial:
        # A WebSocket handshake cannot follow a login redirect; the honest
        # answer to "you are not signed in" at this layer is 401.
        return 401
    except HTTPException as exc:
        return (
            exc.status_code
            if exc.status_code in UPGRADE_DENY_STATUSES
            else UPGRADE_FAIL_CLOSED_STATUS
        )
    return UpgradeAdmission(user)


def websocket_upgrade_guard(
    session_auth: SessionAuth | None = None,
    *requirements: GuardRequirement,
    identities: tuple[SignedKeyAuth, ...] = (),
) -> WebSocketUpgradeGuard:
    """Build a pre-upgrade guard for ``@app.websocket(pattern, guard=...)``.

    The returned callable is invoked by the native server BEFORE the 101
    handshake, with ``(path, query_string, headers, path_params)``. It evaluates
    the same origin policy, session-cookie authentication and ``Require.*``
    chain that :func:`guard_websocket` evaluates after ``accept()`` — but a
    denial here is an HTTP status the client, every proxy and every rate limiter
    in the path can see, and it costs neither a completed handshake nor a
    connection slot.

    The captured path parameters are handed to the requirement chain as
    ``request.path_params``, so a requirement on a parameterized route
    (``/ws/room/{rid:int}``) can decide on the room the client actually asked
    for rather than re-parsing the path.

    The user the session resolved to reaches the handler as ``ws.user`` (a
    ``SessionUser``, or None on a route whose requirements admit anonymous
    connections), on the native server and under ASGI alike, so a handler
    behind this guard resolves nothing again:

        @app.websocket(
            "/ws/chat",
            guard=websocket_upgrade_guard(auth, Require.authenticated()),
        )
        async def chat(ws):
            await ws.accept()
            user = ws.user
            ...

    ``identities`` are the application's API-key middlewares (the
    ``identities`` it hands ``use_web_stack``): a handshake with no session
    that presents a key in ``Authorization: Bearer <key>`` or ``X-API-Key``
    is run through them as an HTTP request is, and the key's principal is
    the connection's user -- ``request.api_key_valid`` set, so
    ``Require.api_key()`` holds. A key one of them refuses is its 401 before
    the 101; a handshake carrying a session cookie is the session's, as on
    HTTP. A key is never read from the query string: a URL is logged by
    every proxy it passes.

    Use this for everything decidable from the handshake — origin, cookie
    identity, roles, permissions, bans. Keep :func:`guard_websocket` for
    requirements that genuinely need the accepted connection (anything reading
    frames the client sends after the upgrade).

    Returns an :class:`UpgradeAdmission` to admit, or 400/401/403/404/429/503
    to refuse.
    """
    spec = GuardSpec(requirements=tuple(requirements))

    def upgrade_guard(
        path: str,
        query_string: str,
        headers: dict[str, str],
        path_params: dict[str, str | int | float | bool],
    ) -> int | UpgradeAdmission:
        # The requirement evaluators compare path params as text (that is what
        # an HTTP route hands them), so a converted value is rendered back to
        # its string form here rather than leaking an int into a str-typed field.
        as_text = {key: str(value) for key, value in path_params.items()}
        # The native gate runs on an accept worker with no event loop of its
        # own, so the async requirement evaluators are driven on a throwaway
        # loop for the duration of this one handshake. Anything raised inside
        # is normalized to a status by _evaluate_upgrade; anything raised by
        # the loop machinery itself is caught by the native side, which
        # fails closed with 403.
        return asyncio.run(
            _evaluate_upgrade(path, headers, as_text, session_auth, spec, identities)
        )

    return upgrade_guard


def guard_websocket(
    session_auth: SessionAuth,
    *requirements: GuardRequirement,
) -> Callable:
    """Decorator that enforces a guard specification on a WebSocket handler.

    First authenticates the WebSocket connection from the session cookie,
    then evaluates the requirement chain. On success, sets ws.user and
    ws.guard before calling the handler.

    Args:
        session_auth: SessionAuth instance for cookie parsing and session lookup.
        *requirements: One or more GuardRequirement instances from Require.* factories.

    Returns:
        Decorator that wraps the WebSocket handler.
    """
    spec = GuardSpec(requirements=tuple(requirements))

    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        async def wrapper(ws, *args, **kwargs):
            # Accept first — ASGI requires accept before close.
            # If the client already disconnected, accept() may raise;
            # return silently since there's no connection to respond to.
            try:
                await ws.accept()
            # The client may have already disconnected before we could accept —
            # there is no live connection to authenticate, guard, or send an
            # error to, so return silently and let the socket close.
            # blind-except: peer gone before accept() — nothing to respond to.
            except Exception:
                return

            # CSWSH defense: reject a disallowed cross-origin handshake before
            # authenticating (same policy as ws_authenticated — one authority).
            if not is_ws_origin_allowed(ws):
                await ws.close(4403, "Origin not allowed")
                return

            # Authenticate from session cookie
            user = await _authenticate_ws(ws, session_auth)

            # Build a request-like object for guard evaluation. The path params
            # come off the connection itself — the router captured them before
            # the handler was reached, on either backend — rather than from
            # kwargs, which neither dispatcher fills.
            ws_request = _WSRequest(
                user=user,
                path=ws.path,
                # bounded: one entry per {param} in the route pattern this
                # connection matched, and the pattern is ours
                path_params={k: str(v) for k, v in ws.path_params.items()},
            )

            # Evaluate guard chain
            try:
                ctx = await evaluate_guard(ws_request, spec)
            except _RedirectDenial:
                # WebSocket handlers don't redirect — convert to 4001 close.
                await ws.send_json(error_frame("Authentication required"))
                await ws.close(4001, "Authentication required")
                return
            except HTTPException as exc:
                ws_code = UPGRADE_DENY_CLOSE_CODES.get(
                    exc.status_code,
                    UPGRADE_DENY_CLOSE_CODES[UPGRADE_FAIL_CLOSED_STATUS],
                )
                await ws.send_json(error_frame(exc.detail))
                await ws.close(ws_code, exc.detail)
                return

            # Attach user and guard context to the WebSocket
            ws.user = user
            ws.guard = ctx
            return await func(ws, *args, **kwargs)

        # Tag for scanner detection
        wrapper._guard_spec = spec
        return wrapper

    return decorator
