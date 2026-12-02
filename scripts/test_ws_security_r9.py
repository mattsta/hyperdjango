"""
Round-9 WebSocket security + lifecycle regression tests.

Covers the fixes for:

  #1 (HIGH SECURITY) realtime.ws_authenticated must VERIFY client identity
     (HMAC signature over the session id + session-store lookup), not trust the
     raw ?token= / cookie value. An unsigned/forged token is rejected; only a
     validly-signed, store-backed session authenticates, and the handler
     receives the VERIFIED principal (a SessionUser), never the raw input.

  #2 (lifecycle) websocket.ZigWebSocket._wait_readable enforces a receive-side
     idle deadline (pong_timeout) so a half-open peer (gone without FIN) is
     reclaimed instead of parking the receive coroutine + fd forever.

Pure-Python: no native rebuild needed. The fd-reuse race fix (#3) and the
channels double-delivery fix (#4) are exercised by their own suites / require
the native .so; assertions that would need the rebuild are noted in the output.
"""

# hyper-test: unit

import asyncio
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango.auth.sessions import InMemorySessionStore, SessionAuth
from hyperdjango.conf import DEFAULTS
from hyperdjango.native._crypto import sign_data
from hyperdjango.realtime import ws_authenticated
from hyperdjango.testkit.wsdouble import RecordingWebSocket
from hyperdjango.websocket import WebSocketDisconnect, ZigWebSocket

PASS = 0
FAIL = 0


def ok(name: str) -> None:
    global PASS
    PASS += 1
    print(f"  PASS: {name}")


def fail(name: str, msg: str = "") -> None:
    global FAIL
    FAIL += 1
    detail = f" -- {msg}" if msg else ""
    print(f"  FAIL: {name}{detail}")


def check(cond: bool, name: str, msg: str = "") -> None:
    ok(name) if cond else fail(name, msg)


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# #1 — ws_authenticated verifies identity
# ---------------------------------------------------------------------------

SECRET = "r9-test-secret-key"


def _fresh_auth() -> tuple[SessionAuth, InMemorySessionStore]:
    store = InMemorySessionStore()
    auth = SessionAuth(secret=SECRET, store=store)
    return auth, store


def test_cross_origin_ws_rejected() -> None:
    """CSWSH: a cross-origin handshake is refused (close 4403) before auth."""
    print("\n=== CSWSH cross-origin handshake rejected ===")
    auth, store = _fresh_auth()
    called: list[object] = []

    @ws_authenticated(session_auth=auth)
    async def handler(ws, user):
        called.append(user)

    # A hijacking page's Origin differs from Host → rejected before any auth.
    ws = RecordingWebSocket(
        query_string="token=whatever",
        headers={"origin": "https://evil.example", "host": "app.example"},
    )
    run(handler(ws))
    check(not called, "cross-origin handshake never reaches handler")
    check(ws.closed and ws.close_code == 4403, "cross-origin closed with 4403")

    # Same-origin is allowed through to auth (which then rejects the bad token 4001).
    ws2 = RecordingWebSocket(
        query_string="token=whatever",
        headers={"origin": "https://app.example", "host": "app.example"},
    )
    run(handler(ws2))
    check(ws2.close_code == 4001, "same-origin proceeds to auth (4001 on bad token)")


def test_forged_query_token_rejected() -> None:
    print("\n=== #1 forged ?token= rejected ===")
    auth, _ = _fresh_auth()
    called: list[object] = []

    @ws_authenticated(session_auth=auth)
    async def handler(ws, user):
        called.append(user)

    # The classic exploit: ?token=admin with no signature.
    ws = RecordingWebSocket(query_string="token=admin")
    run(handler(ws))
    check(not called, "forged raw token does NOT reach handler")
    check(ws.closed and ws.close_code == 4001, "forged token closed with 4001")

    # A well-formed-but-wrong signature (signed with a different secret).
    session_id = "sess-xyz"
    bad = sign_data(session_id, "attacker-secret")
    ws2 = RecordingWebSocket(query_string=f"token={bad}")
    run(handler(ws2))
    check(not called, "token signed with wrong secret rejected")
    check(ws2.close_code == 4001, "wrong-secret token closed 4001")


def test_valid_signed_session_accepted() -> None:
    print("\n=== #1 validly-signed session accepted ===")
    auth, store = _fresh_auth()
    session_id = store.create(
        {"id": 7, "username": "alice", "_principal": "hyper_users"}
    )
    token = auth._sign_session_id(session_id)  # signed the way a login signs

    seen: list[object] = []

    @ws_authenticated(session_auth=auth)
    async def handler(ws, user):
        seen.append(user)

    ws = RecordingWebSocket(query_string=f"token={token}")
    run(handler(ws))
    check(len(seen) == 1, "valid signed token reaches handler")
    principal = seen[0] if seen else None
    # The VERIFIED principal, resolved from the store — not the raw token string.
    check(
        principal is not None and principal.id == 7,
        "handler receives verified SessionUser (id=7)",
        f"got {principal!r}",
    )
    check(
        principal is not None and principal.username == "alice",
        "verified principal carries store-backed username",
    )
    check(not ws.closed, "valid session not closed")


def test_valid_signature_unknown_session_rejected() -> None:
    print("\n=== #1 valid signature over missing session rejected ===")
    auth, _ = _fresh_auth()
    # Correctly signed, but the session id was never created / was deleted.
    token = auth._sign_session_id("never-created")
    called: list[object] = []

    @ws_authenticated(session_auth=auth)
    async def handler(ws, user):
        called.append(user)

    ws = RecordingWebSocket(query_string=f"token={token}")
    run(handler(ws))
    check(not called, "signed-but-absent session rejected (store lookup)")
    check(ws.close_code == 4001, "absent session closed 4001")


def test_valid_signed_cookie_accepted() -> None:
    print("\n=== #1 signed session cookie accepted ===")
    auth, store = _fresh_auth()  # default cookie_name comes from settings
    session_id = store.create({"id": 3, "username": "bob", "_principal": "hyper_users"})
    token = auth._sign_session_id(session_id)

    seen: list[object] = []

    @ws_authenticated(session_auth=auth)
    async def handler(ws, user):
        seen.append(user)

    ws = RecordingWebSocket(headers={"cookie": f"{auth.cookie_name}={token}"})
    run(handler(ws))
    check(len(seen) == 1 and seen[0].id == 3, "valid signed cookie authenticates")


def test_no_credentials_rejected() -> None:
    print("\n=== #1 no credentials rejected ===")
    auth, _ = _fresh_auth()
    called: list[object] = []

    @ws_authenticated(session_auth=auth)
    async def handler(ws, user):
        called.append(user)

    ws = RecordingWebSocket()
    run(handler(ws))
    check(not called and ws.close_code == 4001, "no token/cookie closed 4001")


def test_insecure_mode_is_opt_in_and_loud() -> None:
    print("\n=== #1 raw-token mode is opt-in only ===")
    auth, _ = _fresh_auth()
    seen: list[object] = []

    # Explicit opt-in dev flag: raw token trusted WITHOUT verification.
    @ws_authenticated(session_auth=auth, allow_insecure_raw_token=True)
    async def handler(ws, user):
        seen.append(user)

    ws = RecordingWebSocket(query_string="token=devuser")
    run(handler(ws))
    check(
        seen == ["devuser"],
        "allow_insecure_raw_token=True passes raw value (dev opt-in)",
    )

    # And it is NOT the default — the identical forged token is rejected without
    # the flag (covered by test_forged_query_token_rejected). Assert the default
    # keyword value is False so the secure path is the default.
    import inspect

    sig = inspect.signature(ws_authenticated)
    check(
        sig.parameters["allow_insecure_raw_token"].default is False,
        "allow_insecure_raw_token defaults to False (secure by default)",
    )


# ---------------------------------------------------------------------------
# #2 — receive-side idle deadline finalizes a half-open connection
# ---------------------------------------------------------------------------


def test_idle_deadline_raises_disconnect() -> None:
    print("\n=== #2 idle deadline surfaces disconnect (half-open) ===")

    async def scenario() -> bool:
        # Build a ZigWebSocket WITHOUT running __init__ (which needs native
        # symbols): drive _wait_readable directly. _reader_active=True skips the
        # add_reader syscall so no real fd is touched; the future it awaits is
        # never resolved, mimicking a half-open peer whose fd never goes readable.
        ws = ZigWebSocket.__new__(ZigWebSocket)
        ws._reader_active = True
        ws._readable_fut = None
        ws._fd = -1
        ws._idle_timeout = 0.05  # deadline instead of 120s, for the test

        loop = asyncio.get_running_loop()
        try:
            await ws._wait_readable(loop)
        except WebSocketDisconnect:
            return True
        return False

    raised = run(scenario())
    check(raised, "half-open wait hits pong_timeout -> WebSocketDisconnect(1001)")

    # And with the deadline disabled (<=0), the wait parks (no spurious timeout).
    async def scenario_disabled() -> bool:
        ws = ZigWebSocket.__new__(ZigWebSocket)
        ws._reader_active = True
        ws._readable_fut = None
        ws._fd = -1
        ws._idle_timeout = None  # disabled
        loop = asyncio.get_running_loop()
        try:
            await asyncio.wait_for(ws._wait_readable(loop), 0.1)
        except WebSocketDisconnect:
            return False  # must NOT self-disconnect when disabled
        except TimeoutError:
            return True  # parked as expected — outer wait_for stopped it
        return False

    parked = run(scenario_disabled())
    check(parked, "idle_timeout=None never self-disconnects (unbounded wait)")


def test_config_makes_pong_timeout_effective() -> None:
    print("\n=== #2 pong_timeout config wired to idle deadline ===")
    # WebSocketConfig.current().pong_timeout is what __init__ reads into
    # _idle_timeout. Assert the config surface exposes a positive default so the
    # deadline is active by default (previously the ping/pong config was inert).
    from hyperdjango.websocket import WebSocketConfig

    cfg = WebSocketConfig.current()
    check(
        cfg.pong_timeout_seconds is not None and cfg.pong_timeout_seconds > 0,
        "pong_timeout has a positive default (idle deadline active by default)",
        f"pong_timeout_seconds={cfg.pong_timeout_seconds}",
    )


# ---------------------------------------------------------------------------
# Handshake metadata — the trusted-proxy policy holds over WebSockets too
# ---------------------------------------------------------------------------


def _metadata_ws(
    headers: dict[str, str], peer: tuple[str, int] | None = ("198.51.100.7", 51234)
) -> ZigWebSocket:
    """A ZigWebSocket carrying only handshake metadata (no native symbols).

    __new__ + explicit field assignment because __init__ binds the native I/O
    primitives and probes a real fd; none of that is involved in deciding who
    the client is, which is the whole point of these cases.
    """
    ws = ZigWebSocket.__new__(ZigWebSocket)
    ws.headers = headers
    ws.path = "/ws/chat/lobby"
    ws.query_string = ""
    ws.path_params = {}
    ws._peer = peer
    ws._query_params = None
    ws._cookies = None
    return ws


def test_client_ip_ignores_untrusted_forwarding_headers() -> None:
    """A spoofed X-Forwarded-For must not move client_ip.

    WebSocket connections are rate-limited and audited by client IP exactly like
    HTTP requests, so a handler that believed the header would let one client
    present a fresh identity per connection — defeating the limit and growing
    per-IP buckets without bound. The policy is the SAME one Request.client_ip
    applies: honor a forwarding header only when TRUSTED_PROXY_COUNT is set or
    the socket peer is allow-listed.
    """
    print("\n=== client_ip holds the trusted-proxy policy ===")

    spoofed = _metadata_ws(
        {
            "x-forwarded-for": "203.0.113.9",
            "x-real-ip": "203.0.113.10",
            "host": "example.com",
        }
    )
    check(
        spoofed.client_ip == "198.51.100.7",
        "spoofed X-Forwarded-For does not move client_ip",
        f"got {spoofed.client_ip}",
    )
    check(
        spoofed.peer_ip == "198.51.100.7",
        "peer_ip is the socket peer, never a header",
    )
    check(spoofed.peer_port == 51234, "peer_port is the socket peer's port")

    # A chain of forged hops is just as untrusted as one.
    chained = _metadata_ws({"x-forwarded-for": "203.0.113.9, 203.0.113.11, 10.0.0.1"})
    check(
        chained.client_ip == "198.51.100.7",
        "a forged multi-hop chain does not move client_ip",
        f"got {chained.client_ip}",
    )

    # With ONE trusted proxy hop configured the header is believed, but only as
    # far as that hop: the rightmost entry is the one our own proxy wrote, and a
    # prefix the client forged sits to its left where it is never read.
    with patch.dict(DEFAULTS, {"TRUSTED_PROXY_COUNT": 1}):
        trusted = _metadata_ws({"x-forwarded-for": "203.0.113.9"})
        check(
            trusted.client_ip == "203.0.113.9",
            "with one trusted hop the proxy's entry is the client",
            f"got {trusted.client_ip}",
        )
        forged_prefix = _metadata_ws({"x-forwarded-for": "203.0.113.9, 10.0.0.1"})
        check(
            forged_prefix.client_ip == "10.0.0.1",
            "a prefix prepended by the client is never read as the client",
            f"got {forged_prefix.client_ip}",
        )

    # No peer address at all must not become someone else's address.
    unknown = _metadata_ws({"x-forwarded-for": "203.0.113.9"}, peer=None)
    check(
        unknown.client_ip == "127.0.0.1",
        "an unavailable peer stays local, never the forwarded value",
        f"got {unknown.client_ip}",
    )


def test_cookies_and_query_params_parse_from_the_handshake() -> None:
    """A handshake is an HTTP request: its cookies and query are readable."""
    print("\n=== handshake cookies and query string are parsed ===")

    ws = _metadata_ws({"cookie": "sid=abc123; theme=dark; empty="})
    check(
        ws.cookies == {"sid": "abc123", "theme": "dark", "empty": ""},
        "cookies parse from the handshake Cookie header",
        f"got {ws.cookies}",
    )
    check(ws.cookies is ws.cookies, "cookies parse once and are cached")

    bare = _metadata_ws({})
    check(bare.cookies == {}, "no Cookie header yields an empty mapping")

    # A hostile Cookie header must not be able to break a connection: the
    # hardened parser degrades to a best-effort split rather than raising.
    hostile = _metadata_ws({"cookie": "sid=%80%FF; ok=1"})
    check(
        isinstance(hostile.cookies, dict) and hostile.cookies.get("ok") == "1",
        "a Cookie header that cannot decode still yields what it can",
        f"got {hostile.cookies}",
    )

    ws = _metadata_ws({})
    ws.query_string = "room=lobby&tag=a&tag=b&blank="
    check(
        ws.query_params == {"room": ["lobby"], "tag": ["a", "b"], "blank": [""]},
        "query_params keeps repeats and blank values",
        f"got {ws.query_params}",
    )
    check(ws.query("room") == "lobby", "query() returns the first value")
    check(ws.query("absent", "d") == "d", "query() falls back to the default")


def main() -> int:
    test_cross_origin_ws_rejected()
    test_forged_query_token_rejected()
    test_valid_signed_session_accepted()
    test_valid_signature_unknown_session_rejected()
    test_valid_signed_cookie_accepted()
    test_no_credentials_rejected()
    test_insecure_mode_is_opt_in_and_loud()
    test_idle_deadline_raises_disconnect()
    test_config_makes_pong_timeout_effective()
    test_client_ip_ignores_untrusted_forwarding_headers()
    test_cookies_and_query_params_parse_from_the_handshake()

    print(f"\n{'=' * 60}")
    print(f"RESULTS: {PASS} passed, {FAIL} failed")
    print("=" * 60)
    print(
        "\nNOTE (native-rebuild-dependent, NOT asserted here):\n"
        "  - #3 fd-reuse race: the post-write_mutex alive re-check in\n"
        "    ws_send/ws_send_bytes/ws_send_text_bytes lives in\n"
        "    zig/src/websocket_server.zig and needs the orchestrator rebuild.\n"
        "  - #2 end-to-end half-open reclaim over a real native fd also needs\n"
        "    the rebuilt .so; this suite proves the Python deadline logic only."
    )
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
