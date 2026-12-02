"""Minimal app fixture for WebSocket pre-upgrade gate tests (no database).

Exercises the native gate that runs BEFORE the 101 handshake: an unguarded
echo route, routes whose `guard=` callable denies with each supported status,
a guard that raises, a guard that returns something nonsensical, and a guard
that admits. Not a showcase app.
"""

import contextvars
import os
import threading

from hyperdjango._hyperdjango_native import _server_add_ws_route

from hyperdjango import HyperApp
from hyperdjango.websocket import WebSocketConfig, WebSocketDisconnect

app = HyperApp(title="ws-gate-fixture")

# A small message ceiling so over-limit frames and over-limit reassembled
# messages can be exercised with kilobytes instead of the 16 MB default.
MAX_MESSAGE_SIZE = 64 * 1024

# Threads that re-register /ws/churn in a tight loop, enabled with
# WS_GATE_REREGISTER=1. Each iteration installs a brand-new wrapper closure, so
# the registry drops the previous handler's last reference — the exact race an
# accepting worker used to lose when it held a borrowed pointer across a GIL gap.
_CHURN_THREADS = 8


async def _echo_loop(ws) -> None:
    """Echo every frame back until the peer goes away."""
    try:
        while True:
            msg = await ws.receive()
            if isinstance(msg, bytes):
                await ws.send_bytes(msg)
            else:
                await ws.send_text(msg)
    except WebSocketDisconnect:
        pass


async def _echo(ws) -> None:
    await ws.accept()
    await _echo_loop(ws)


def _deny_with(status: int):
    """A guard that always refuses with `status`."""

    def guard(
        path: str,
        query_string: str,
        headers: dict[str, str],
        path_params: dict[str, str | int | float | bool],
    ) -> int:
        return status

    return guard


def _deny_unless_token(
    path: str,
    query_string: str,
    headers: dict[str, str],
    path_params: dict[str, str | int | float | bool],
) -> int:
    """Admit only when the handshake carries the expected bearer token."""
    if headers.get("authorization") == "Bearer let-me-in":
        return 0
    return 401


def _raises(
    path: str,
    query_string: str,
    headers: dict[str, str],
    path_params: dict[str, str | int | float | bool],
) -> int:
    raise RuntimeError("guard blew up")


def _returns_garbage(
    path: str,
    query_string: str,
    headers: dict[str, str],
    path_params: dict[str, str | int | float | bool],
) -> int:
    # Not an int, not None, not a bool — the gate must fail closed.
    return "yes please"


async def _async_guard(
    path: str,
    query_string: str,
    headers: dict[str, str],
    path_params: dict[str, str | int | float | bool],
) -> int:
    # A coroutine cannot be awaited on the accept worker; the gate refuses it
    # rather than admitting an unevaluated policy.
    return 0


def _admits(
    path: str,
    query_string: str,
    headers: dict[str, str],
    path_params: dict[str, str | int | float | bool],
) -> None:
    """Returning None admits — the natural shape of a raise-on-denial guard."""
    return None


async def _report_metadata(ws) -> None:
    """Send everything the handshake told us, then echo.

    One text frame of JSON on connect so a test can assert the exact contents
    of `path_params`, `query_params`, `cookies` and the resolved `client_ip`
    without inventing a protocol per case.
    """
    await ws.accept()
    await ws.send_json(
        {
            "path": ws.path,
            "path_params": ws.path_params,
            "path_params_types": {
                key: type(value).__name__ for key, value in ws.path_params.items()
            },
            "query_string": ws.query_string,
            "query_params": ws.query_params,
            "cookies": ws.cookies,
            "peer_ip": ws.peer_ip,
            "peer_port": ws.peer_port,
            "client_ip": ws.client_ip,
        }
    )
    await _echo_loop(ws)


def _deny_room_13(
    path: str,
    query_string: str,
    headers: dict[str, str],
    path_params: dict[str, str | int | float | bool],
) -> int:
    """A guard that decides on the ROOM, not the raw path.

    Only possible because the gate hands the guard the parameters the router
    already captured — re-parsing the path inside the guard would be a second,
    divergent copy of the routing it just went through.
    """
    return 403 if path_params.get("rid") == 13 else 0


app.websocket("/ws/echo")(_echo)
# Parameterized patterns: these resolve through the WebSocket radix trie, so a
# real path (/ws/room/7) reaches the handler while a segment that fails its
# declared converter (/ws/room/abc) is a 404 written before any 101.
app.websocket("/ws/room/{rid:int}")(_echo)
app.websocket("/ws/chat/{room}")(_echo)
app.websocket("/ws/chat/lobby")(_echo)
app.websocket("/ws/tail/*rest")(_echo)
app.websocket("/ws/meta/{rid:int}")(_report_metadata)
app.websocket("/ws/meta-str/{room}")(_report_metadata)
app.websocket("/ws/meta-tail/*rest")(_report_metadata)
app.websocket("/ws/guarded-room/{rid:int}", guard=_deny_room_13)(_echo)
app.websocket("/ws/denied-403", guard=_deny_with(403))(_echo)
app.websocket("/ws/denied-429", guard=_deny_with(429))(_echo)
app.websocket("/ws/denied-503", guard=_deny_with(503))(_echo)
app.websocket("/ws/denied-418", guard=_deny_with(418))(_echo)
app.websocket("/ws/token", guard=_deny_unless_token)(_echo)
app.websocket("/ws/raises", guard=_raises)(_echo)
app.websocket("/ws/garbage", guard=_returns_garbage)(_echo)
app.websocket("/ws/async-guard", guard=_async_guard)(_echo)
app.websocket("/ws/admitted", guard=_admits)(_echo)
app.websocket("/ws/churn")(_echo)


async def _close_long_reason(ws) -> None:
    """Close with a reason far past the control-frame limit.

    The multi-byte characters make truncation-on-a-character-boundary
    observable: a naive byte cut would leave the reason invalid UTF-8.
    """
    await ws.accept()
    await ws.close(1000, "é" * 200)


app.websocket("/ws/long-reason")(_close_long_reason)


def _churn_route() -> None:
    while True:
        _server_add_ws_route(
            "/ws/churn", HyperApp._wrap_ws_handler_for_zig(_echo), None
        )


@app.on_startup
def _apply_ws_limits() -> None:
    WebSocketConfig(max_message_size=MAX_MESSAGE_SIZE).apply()


@app.on_startup
def _start_churn() -> None:
    if os.environ.get("WS_GATE_REREGISTER") != "1":
        return
    for _ in range(_CHURN_THREADS):
        threading.Thread(
            target=_churn_route, daemon=True, context=contextvars.Context()
        ).start()


app.mount_health()


if __name__ == "__main__":
    app.run(
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "19902")),
    )
