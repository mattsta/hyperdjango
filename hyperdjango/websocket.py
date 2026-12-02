"""
WebSocket support for HyperApp.

Features:
- Subprotocol negotiation (Sec-WebSocket-Protocol)
- Permessage-deflate extension awareness
- Configurable ping/pong keepalive
- Max message size enforcement
- Per-connection backpressure (bounded queue)

Usage:
    @app.websocket("/ws/chat")
    async def chat(ws):
        await ws.accept(subprotocol="chat-v1")
        while True:
            data = await ws.receive_text()
            await ws.send_text(f"Echo: {data}")
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from hyperdjango._hyperdjango_native import (
    _server_get_ws_config,
    _server_set_ws_config,
    _ws_close,
    _ws_flush_send,
    _ws_get_fd,
    _ws_pong_age,
    _ws_read_close,
    _ws_recv,
    _ws_release,
    _ws_send_bytes,
    _ws_send_ping,
    _ws_send_text_bytes,
    _ws_try_recv,
    _ws_try_send,
)
from hyperdjango._lazy import SafeLazy
from hyperdjango.client_ip import resolve_client_ip
from hyperdjango.conf import get_setting, resolve_thread_count
from hyperdjango.database import mark_loop_multiplexing
from hyperdjango.native import (
    fast_json_dumps,
    fast_json_loads,
    parse_cookies,
    parse_query_string,
)
from hyperdjango.shutdown import SERVER_SHUTDOWN, SHUTDOWN_REASON
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.threadstart import (
    ContextIsolatingExecutor,
    isolate_default_executor,
    platform_thread,
)

if TYPE_CHECKING:
    # Named only in annotations: the auth package imports far more than this
    # transport module needs, and the guard that produces a user imports this.
    # A key principal is what an API-key identity establisher admits a
    # handshake as (``websocket_upgrade_guard(identities=...)``).
    from hyperdjango.auth.key_auth import KeyPrincipal
    from hyperdjango.auth.user import SessionUser

# ── Fallback blocking-recv executor ────────────────────────────────────────
#
# The receive path is normally non-blocking and selector-driven (see
# _recv_one: _ws_try_recv + loop.add_reader), so no thread is parked per
# message. This executor is a defensive FALLBACK, used only if the connection
# fd is unavailable or the running loop doesn't support add_reader — then the
# blocking `_ws_recv` is offloaded here. A single process-wide, bounded pool
# (never one-per-connection) keeps that fallback from multiplying threads.


# Double-checked locking, NOT functools.cache: under free-threaded CPython
# functools.cache is not atomic, so a racing first-call would build several
# ThreadPoolExecutors — extra threads that leak and blow the pool budget.
# The lock guarantees exactly one executor is ever constructed and published.
def _make_ws_recv_executor() -> ContextIsolatingExecutor:
    workers = resolve_thread_count().resolved
    # Isolating: the pool is built on the first fallback recv, inside some
    # connection's context, and a plain pool's workers would keep that
    # context as their baseline.
    return ContextIsolatingExecutor(
        max_workers=workers, thread_name_prefix="hyperdjango-ws-recv"
    )


# Exactly one recv executor per process (SafeLazy — the audited DCL primitive):
# a fresh one per fallback recv would leak threads and blow the pool budget.
_ws_recv_executor_lazy: SafeLazy[ContextIsolatingExecutor] = SafeLazy(
    _make_ws_recv_executor
)


def _ws_recv_executor() -> ContextIsolatingExecutor:
    return _ws_recv_executor_lazy.get()


# ── Shared event-loop pool (the default WebSocket concurrency model) ────────
#
# Default model: the native accept-worker thread runs a connection's handler
# to completion and is blocked for the connection's whole lifetime, so the
# max number of *live* connections equals the thread-pool size. That's great
# for throughput (real multi-core parallelism under free-threaded Python) but
# caps concurrent connections at HYPER_THREAD_POOL_SIZE.
#
# Shared-loop model: a small fixed set of persistent asyncio event loops (one
# per thread), each MULTIPLEXING many connections via the same add_reader
# receive path used everywhere else. The accept-worker only performs the
# handshake, then hands the connection to a loop and returns immediately — so
# concurrent connections are bounded by fds/memory, not by the thread pool,
# while still using every core (one loop per core). This is the standard
# high-connection-count async-server shape; it's opt-in while it soaks.


class _WsLoopPool:
    """A fixed set of event loops, each running forever on its own thread.

    Connections are assigned to loops round-robin by connection id, so a
    given connection's coroutine — and therefore all of its I/O and its final
    release — always run on exactly one loop thread (the single-owner
    invariant the native release path relies on)."""

    def __init__(self, n: int):
        self._loops: list[asyncio.AbstractEventLoop] = []
        for i in range(n):
            loop = asyncio.new_event_loop()
            # Each loop multiplexes many connections, so a blocking DB
            # round-trip in a handler would stall all of them. Flag the loop
            # so the DB layer offloads those round-trips to its bounded
            # executor instead of running them inline. See
            # database.mark_loop_multiplexing.
            mark_loop_multiplexing(loop)
            # Handlers on this loop call run_in_executor(None, ...) too, and
            # the loop outlives every connection it serves.
            isolate_default_executor(loop, f"hyperdjango-ws-loop-{i}-offload")
            # An EMPTY context: the pool is built on the first WebSocket
            # connection, inside that connection's context, and the loop
            # thread would otherwise keep its tenant and trace for good. A
            # connection's coroutine does not run in this context — it is
            # scheduled with run_coroutine_threadsafe, which copies the
            # submitter's — but the loop's own work outside any handle (its
            # exception handler, for one) does.
            platform_thread(loop.run_forever, name=f"hyperdjango-ws-loop-{i}").start()
            self._loops.append(loop)

    def submit(self, coro, conn_id: int) -> None:
        loop = self._loops[conn_id % len(self._loops)]
        asyncio.run_coroutine_threadsafe(coro, loop)


_ws_pool: _WsLoopPool | None = None
_ws_pool_lock = threading.Lock()


def _ws_concurrency_mode() -> str:
    """Resolve the WebSocket concurrency model: "shared" (default) or "thread".

    Discoverable/overridable via the WEBSOCKET_CONCURRENCY setting
    (Django `HYPERDJANGO_WEBSOCKET_CONCURRENCY`, env
    `HYPER_WEBSOCKET_CONCURRENCY`, or DEFAULTS): "shared" or "thread".
    """
    try:
        mode = str(get_setting("WEBSOCKET_CONCURRENCY")).lower()
    # If settings can't be read (early startup, misconfigured Django settings
    # module) fall back to the documented default "shared" mode.
    # blind-except: config-read failure falls back to the default WS mode.
    except Exception:
        mode = "shared"
    return "thread" if mode == "thread" else "shared"


def _ws_loop_pool() -> _WsLoopPool | None:
    """Return the shared event-loop pool (the DEFAULT WebSocket model), or
    None when the concurrency model is explicitly set to "thread"
    (one-OS-thread-per-connection).

    Multiplexing connections over a small pool of event loops is the correct
    default for a WebSocket server: it removes the thread-pool connection
    ceiling, keeps multi-core throughput, and holds memory ~flat as
    connections grow. "thread" mode remains available for handlers that do
    heavy synchronous per-message CPU work.
    """
    if _ws_concurrency_mode() == "thread":
        return None
    global _ws_pool
    if _ws_pool is None:
        with _ws_pool_lock:
            if _ws_pool is None:
                try:
                    configured = int(get_setting("WEBSOCKET_LOOP_COUNT") or 0)
                # If settings can't be read fall back to 0 (auto-size from
                # cpu_count below) rather than failing pool construction.
                # blind-except: config-read failure auto-sizes the loop pool.
                except Exception:
                    configured = 0
                n = configured if configured > 0 else min(os.cpu_count() or 4, 8)
                _ws_pool = _WsLoopPool(max(1, n))
    return _ws_pool


# ── Native telemetry metrics (P5.2) ────────────────────────────────────────

_ws_connections_accepted = _tel_metrics.Counter(
    "hyperdjango_ws_connections_accepted_total",
    "Total WebSocket connections accepted",
)
_ws_connections_closed = _tel_metrics.Counter(
    "hyperdjango_ws_connections_closed_total",
    "Total WebSocket connections closed",
)
_ws_active_connections = _tel_metrics.Gauge(
    "hyperdjango_ws_active_connections",
    "Current number of open WebSocket connections",
)
_ws_messages_sent = _tel_metrics.Counter(
    "hyperdjango_ws_messages_sent_total",
    "Total WebSocket messages sent by the server",
)

# RFC 6455 opcodes passed to the native _ws_try_send / _ws_send_ping.
_WS_OP_TEXT = 0x1
_WS_OP_BINARY = 0x2
_WS_OP_PING = 0x9

# SendResult codes returned by _ws_try_send / _ws_flush_send / _ws_send_ping
# (must match SendResult in websocket_server.zig).
_WS_SENT = 0  # fully drained
_WS_WOULD_BLOCK = 1  # buffered natively — register add_writer and flush later
_WS_SHED = 2  # backlog past high-water — drop the slow consumer (close 1013)
_WS_CLOSED = 3  # transport error / connection dead — disconnect

#: RFC 6455 §7.4.1 "going away": the close code a connection gets when the
#: server shuts down (or the channel it was serving is removed).
GOING_AWAY_CLOSE_CODE = 1001

#: How long a peer has to answer this side's close frame with its own before
#: the connection is released: a connection told it is going away (its handler
#: is cancelled at this bound), and any close() -- the release waits for the
#: peer's close so the TCP connection ends with FIN, not RST. Short: the
#: server's drain waits on it, and a peer that does not answer in this long is
#: not going to.
SHUTDOWN_CLOSE_GRACE_S = 2.0


# RFC 6455 §7.4.1 close codes a server may put on the wire, plus the 3000-4999
# application range. 1004 is undefined and 1005/1006/1015 are reserved for local
# reporting only — none of them may appear in a close frame.
_SERVER_CLOSE_CODES: frozenset[int] = frozenset(
    {1000, 1001, 1002, 1003, 1007, 1008, 1009, 1010, 1011, 1012, 1013, 1014}
)
# §5.5: a close frame's payload is 125 bytes at most, two of which are the code.
_MAX_CLOSE_REASON_BYTES = 123


def validate_close(code: int, reason: str) -> str:
    """Check a close code and fit the reason inside the control-frame limit.

    A close frame is a control frame, so its whole payload must be ≤125 bytes.
    Both backends validate identically here so an application gets the same
    ``ValueError`` whether it is served natively or over ASGI, rather than a
    protocol violation on one and not the other. The reason is truncated on a
    UTF-8 character boundary — a reason cut mid-sequence would itself be a §8.1
    violation.
    """
    if code not in _SERVER_CLOSE_CODES and not (3000 <= code <= 4999):
        raise ValueError(
            f"invalid WebSocket close code {code} "
            "(expected 1000-1003, 1007-1014, or 3000-4999)"
        )
    encoded = reason.encode("utf-8")
    if len(encoded) <= _MAX_CLOSE_REASON_BYTES:
        return reason
    return encoded[:_MAX_CLOSE_REASON_BYTES].decode("utf-8", "ignore")


def is_ws_origin_allowed_headers(headers: dict[str, str]) -> bool:
    """CSWSH defense: may a handshake carrying these headers connect?

    The single authority for WebSocket origin policy, expressed over the raw
    header mapping so it can run either against a live connection
    (:func:`is_ws_origin_allowed`) or on the pre-upgrade path, where no
    WebSocket object exists yet.

    Cross-Site WebSocket Hijacking: a malicious page opens ``wss://your-app/…``
    from a victim's browser, which auto-sends the app's ambient cookies. SameSite
    cookies mitigate this, but Origin validation is the defense-in-depth every
    auth path should apply. Policy:

    - **No Origin header → allowed.** Only browsers send Origin, and only browsers
      auto-attach the victim's cookies, so CSWSH is browser-only; a native/CLI
      client (no Origin) must supply its own credentials and can't be hijacked.
    - **Same-origin** (Origin host == Host header) → allowed.
    - **Cross-origin** → allowed only if listed in ``WS_ALLOWED_ORIGINS`` (or ``*``).
    """
    origin = (headers.get("origin") or "").strip()
    if not origin:
        return True
    host = (headers.get("host") or "").strip()
    if host and urlparse(origin).netloc == host:
        return True
    allowed = get_setting("WS_ALLOWED_ORIGINS") or []
    return "*" in allowed or origin in allowed


def is_ws_origin_allowed(ws) -> bool:
    """CSWSH defense for a live WebSocket — see is_ws_origin_allowed_headers."""
    return is_ws_origin_allowed_headers(ws.headers or {})


# ── Routing ─────────────────────────────────────────────────────────────────

#: The synthetic method WebSocket patterns are registered under, in both the
#: native trie and the Python-side router. Not an HTTP verb, so a WebSocket
#: route can never be reached by an HTTP request and vice versa.
WS_ROUTE_METHOD = "WEBSOCKET"


@dataclass(slots=True, frozen=True)
class UpgradeAdmission:
    """A pre-upgrade guard's admission that names who is connecting.

    A guard that authenticated the handshake returns this instead of ``0``,
    and the connection is handed ``user`` as ``ws.user`` on every serving path
    (native and ASGI). The handler reads the answer the guard admitted on
    rather than resolving the session again — a second store read, and a
    second decision that could come out differently from the one that let the
    socket in.
    """

    user: SessionUser | KeyPrincipal | None


@dataclass(slots=True, frozen=True)
class UpgradeVerdict:
    """What a pre-upgrade guard decided: ``status`` 0 admits, anything else is
    the HTTP status to refuse with; ``user`` is who an admission named."""

    status: int
    user: SessionUser | KeyPrincipal | None = None


#: A pre-upgrade policy callable: (path, query_string, headers, path_params) →
#: 0/None to admit, an UpgradeAdmission to admit naming the user, or
#: 400/401/403/404/429/503 to refuse before the handshake.
type WebSocketUpgradeGuard = Callable[
    [str, str, dict[str, str], dict[str, str | int | float | bool]],
    int | UpgradeAdmission | None,
]

#: The only statuses a pre-upgrade guard may refuse with. The gate answers with
#: a bare status line, so an exotic code would tell the peer nothing a 403 does
#: not — and a guard that malfunctions must never accidentally ADMIT.
UPGRADE_DENY_STATUSES: frozenset[int] = frozenset({400, 401, 403, 404, 429, 503})

#: What a guard that did not return a usable verdict collapses to: raised,
#: returned a coroutine (there is no event loop at the gate), returned a
#: non-integer, or named a status outside the set above.
UPGRADE_FAIL_CLOSED_STATUS = 403

#: A refusal's WebSocket close code, for the ASGI servers that do not implement
#: the denial-response extension and can only carry a close code. Also what the
#: post-accept guard decorator closes with, so "what this refusal is called" has
#: one answer whether it was decided before or after the handshake.
UPGRADE_DENY_CLOSE_CODES: frozendict[int, int] = frozendict(
    {
        400: 4400,
        401: 4001,
        403: 4003,
        404: 4004,
        429: 4029,
        503: 4503,
    }
)


def evaluate_upgrade_guard(
    guard: WebSocketUpgradeGuard,
    path: str,
    query_string: str,
    headers: dict[str, str],
    path_params: dict[str, str | int | float | bool],
) -> UpgradeVerdict:
    """Run a route's pre-upgrade guard and reduce its answer to a verdict.

    THE pre-upgrade verdict, for every serving path. The native server hands
    each route this function rather than the guard the application registered,
    and the ASGI backend calls it directly, so "what does this guard's return
    value mean" cannot come to mean two things — which is what it did while the
    ladder existed only inside the native gate and the ASGI backend never
    consulted ``_ws_guards`` at all.

    Fail-closed by construction, in the order the native gate documents:

    * an :class:`UpgradeAdmission` admits and names the connection's user;
    * ``None`` admits — the natural return of a guard that only raises;
    * ``True``/``False`` admit/refuse — bools are checked BEFORE integers
      because a Python bool IS an integer, and ``True`` would otherwise
      normalize to a refusal;
    * ``0`` admits, and any other integer refuses with that status when it is
      one of :data:`UPGRADE_DENY_STATUSES`;
    * anything else — a raised exception, a coroutine (an ``async def`` guard:
      the gate runs where no event loop is available, and admitting an
      un-awaited awaitable would defeat the guard entirely), a non-integer, an
      out-of-set status — refuses with
      :data:`UPGRADE_FAIL_CLOSED_STATUS`.

    The guard's own exception text is never returned or reflected: a denial
    must not tell an unauthenticated peer anything about why.
    """
    try:
        verdict = guard(path, query_string, headers, path_params)
    # blind-except: a guard that raises is a guard that did not admit; its text
    # must not reach an unauthenticated peer, so the exception becomes a status.
    except Exception:
        return _FAIL_CLOSED
    if isinstance(verdict, UpgradeAdmission):
        return _ADMIT if verdict.user is None else UpgradeVerdict(0, verdict.user)
    if verdict is None:
        return _ADMIT
    if verdict is True:
        return _ADMIT
    if verdict is False:
        return _FAIL_CLOSED
    if isinstance(verdict, int):
        if verdict == 0:
            return _ADMIT
        return _REFUSALS.get(verdict, _FAIL_CLOSED)
    # An un-awaited coroutine is closed rather than left to be collected: the
    # decision is already made, and a dangling coroutine would surface later as
    # a "never awaited" warning from an unrelated line.
    if asyncio.iscoroutine(verdict):
        verdict.close()
    return _FAIL_CLOSED


# The verdicts that carry no user, built once.
_ADMIT = UpgradeVerdict(0)
_FAIL_CLOSED = UpgradeVerdict(UPGRADE_FAIL_CLOSED_STATUS)
_REFUSALS: frozendict[int, UpgradeVerdict] = frozendict(
    {status: UpgradeVerdict(status) for status in UPGRADE_DENY_STATUSES}
)


#: Values a path converter can produce. `str` unless the pattern annotated the
#: segment (`{rid:int}` → int, `{ratio:float}` → float, `{on:bool}` → bool).
type PathParamValue = str | int | float | bool


def resolve_channel_name(
    pattern: str,
    path_params: dict[str, PathParamValue],
    channel_name: str | None = None,
) -> str:
    """Name the channel a WebSocket route's connection belongs to.

    With an explicit `channel_name`, `{param}` placeholders in it are replaced
    by their captured values. Without one the name is derived from the WHOLE
    pattern — every static segment literally, every parameter segment by its
    captured value — joined with ``:``. So ``/ws/chat/{room}`` with
    ``room=lobby`` is ``ws:chat:lobby``.

    Using the whole pattern is what keeps two routes that happen to share a
    parameter value apart: ``/ws/chat/{room}`` and ``/ws/game/{room}`` would
    both be ``lobby`` if only the last segment counted, and every message in one
    would be delivered to the other.
    """
    if channel_name is not None:
        for key, value in path_params.items():
            channel_name = channel_name.replace(f"{{{key}}}", str(value))
        return channel_name

    parts: list[str] = []
    for segment in pattern.strip("/").split("/"):
        if not segment:
            continue
        if segment.startswith("{") and segment.endswith("}"):
            name = segment[1:-1].split(":", 1)[0]
            parts.append(str(path_params.get(name, segment)))
        elif segment.startswith("*"):
            parts.append(str(path_params.get(segment[1:], segment)))
        else:
            parts.append(segment)
    return ":".join(parts)


@dataclass(slots=True, frozen=True)
class WebSocketConfig:
    """The native WebSocket server's protocol limits.

    The field defaults mirror the native server's compiled-in values, so an
    unconfigured ``WebSocketConfig().apply()`` changes nothing.
    :meth:`from_settings` is what the startup bridge uses, which is what lets a
    deployment move these at all — the native values used to be reachable only
    by editing and rebuilding the extension.
    """

    max_message_size: int = 16 * 1024 * 1024  # 16 MB
    #: Seconds between server pings; None: no pings (the platform's one
    #: spelling of "none" -- 0 is refused).
    ping_interval_seconds: int | None = 30
    #: Seconds without a pong before the peer is dropped -- generous for
    #: mobile/wireless/laptop; None: never dropped for silence.
    pong_timeout_seconds: int | None = 120

    def __post_init__(self) -> None:
        for name, value in (
            ("ping_interval_seconds", self.ping_interval_seconds),
            ("pong_timeout_seconds", self.pong_timeout_seconds),
        ):
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value <= 0
            ):
                raise ValueError(
                    f"WebSocketConfig.{name} must be a whole number of seconds "
                    f"above 0, or None for none (0 is not a spelling of none), "
                    f"got {value!r}"
                )

    def apply(self) -> None:
        """Push this configuration into the native WebSocket server, whose
        ABI spells "none" 0 -- the one place that spelling exists."""
        _server_set_ws_config(
            self.max_message_size,
            self.ping_interval_seconds or 0,
            self.pong_timeout_seconds or 0,
        )

    @staticmethod
    def from_settings() -> WebSocketConfig:
        """Build the configuration the current settings describe."""
        return WebSocketConfig(
            max_message_size=int(get_setting("WS_MAX_MESSAGE_SIZE")),
            # None in the setting is "no pings", and so it is here.
            ping_interval_seconds=get_setting("WS_PING_INTERVAL_SECONDS"),
            pong_timeout_seconds=int(get_setting("WS_PONG_TIMEOUT_SECONDS")),
        )

    @staticmethod
    def current() -> WebSocketConfig:
        """Read the configuration the native server is actually running with."""
        size, ping, pong = _server_get_ws_config()
        return WebSocketConfig(
            max_message_size=size,
            ping_interval_seconds=ping or None,
            pong_timeout_seconds=pong or None,
        )


class ZigWebSocket:
    """WebSocket connection backed by the native Zig server.

    Provides the same API as the ASGI WebSocket but backed by Zig I/O:
    - _ws_try_send(conn_id, opcode, data) sends a frame non-blocking (buffering
      any remainder); the writer selector drains the backlog (no HOL blocking)
    - _ws_try_recv(conn_id) reads the next frame non-blocking (selector-driven)
    - _ws_send_ping(conn_id, payload) drives loop-side keepalive
    - _ws_close(conn_id, code, reason) sends a close frame

    The Zig server calls the Python handler ONCE on connect with
    (conn_id, headers_dict, path, query_string, path_params, peer). The handler
    uses this adapter to drive bidirectional communication.
    """

    def __init__(
        self,
        conn_id: int,
        headers: dict[str, str],
        path: str,
        query_string: str,
        path_params: dict[str, str | int | float | bool],
        peer: tuple[str, int] | None,
        user: SessionUser | KeyPrincipal | None = None,
    ):
        self._conn_id = conn_id
        # Who the route's upgrade guard admitted this connection as (see
        # UpgradeAdmission), or None when the route has no authenticating
        # guard. A post-accept guard decorator may set it instead.
        self.user = user
        # The native primitives are bound per instance rather than called as
        # module globals so a connection can be driven by a stand-in in tests
        # and so the fd-unavailable fallbacks below have one place to look.
        self._send_binary = _ws_send_bytes
        self._native_send_text_bytes = _ws_send_text_bytes
        self._try_send = _ws_try_send
        self._flush_send = _ws_flush_send
        self._send_ping = _ws_send_ping
        self._pong_age_fn = _ws_pong_age
        self._recv = _ws_recv
        self._try_recv = _ws_try_recv
        self._read_close = _ws_read_close
        self._close_fn = _ws_close
        self._release_fn = _ws_release
        self.headers = headers
        self.path = path
        self.query_string = query_string
        # The parameters the router captured from the path, already converted to
        # the types the pattern declared ({rid:int} → int).
        self.path_params = path_params
        # The socket peer as (ip, port), or None when the address could not be
        # read. Kept raw and separate from client_ip: peer_ip is the one address
        # a client cannot spoof, and client_ip is what the trusted-proxy policy
        # makes of it.
        self._peer = peer
        self._query_params: dict[str, list[str]] | None = None
        self._cookies: dict[str, str] | None = None
        self._accepted = False
        # Non-blocking receive path (see _recv_one): waits for readability via
        # the event loop's own selector instead of a ThreadPoolExecutor. Falls
        # back to the executor-based blocking path only if the fd is
        # unavailable or the loop doesn't support add_reader.
        try:
            self._fd = _ws_get_fd(conn_id)
        # Probing the native fd is an optimization; if it's unavailable we set it
        # None and fall back to the executor-based blocking receive path
        # (see _recv_one). Correctness is unaffected, only the receive strategy.
        # blind-except: fd probe is best-effort — falls back to blocking recv.
        except Exception:
            self._fd = None
        # Receive-side idle deadline (half-open detection). If the peer vanishes
        # without a FIN, the fd never becomes readable and _wait_readable would
        # park forever — leaking the receive coroutine, the fd, and the native
        # WsConn. Bound each readability wait by the configured pong_timeout so a
        # dead peer is reclaimed. This is what makes the pong_timeout WebSocket
        # config actually take effect on the receive path. None disables it.
        _cfg = WebSocketConfig.current()
        pong_timeout = _cfg.pong_timeout_seconds
        self._idle_timeout: float | None = (
            float(pong_timeout) if pong_timeout is not None else None
        )
        self._pong_timeout: float | None = self._idle_timeout
        # Keepalive: proactively ping an idle-but-alive peer so its pong keeps the
        # idle deadline from firing (the real gain over idle-only reaping), and
        # reap a peer that has gone silent past pong_timeout. Driven from the loop
        # via call_later on top of the non-blocking send path — no background
        # thread. None disables. Makes the ping interval config actually take effect.
        ping_interval = _cfg.ping_interval_seconds
        self._ping_interval: float = (
            float(ping_interval) if ping_interval is not None else 0.0
        )
        self._keepalive_handle: asyncio.TimerHandle | None = None
        # The selector reader is registered once (lazily, on first wait) and
        # left registered for the connection's lifetime — see _wait_readable.
        self._reader_active = False
        self._readable_fut: asyncio.Future | None = None
        # Send-side selector writer (symmetric to the reader): registered when a
        # send would block, drives _flush_send, removed once the backlog drains.
        # Futures parked in _drain_waiters are resolved when the buffer empties.
        self._writer_active = False
        self._drain_waiters: list[asyncio.Future] = []
        # Readability gate for the receive path. When False we KNOW the last
        # non-blocking recv drained to EAGAIN (no complete frame buffered, kernel
        # not readable), so _recv_one skips the optimistic _try_recv and waits for
        # the add_reader callback instead of paying a wasted would-block recv per
        # loop. The callback (_on_readable) sets it True; an EAGAIN clears it; a
        # returned frame LEAVES it True so a buffered batch keeps draining without
        # ever waiting on the kernel. Starts True so the first receive still does
        # one optimistic recv — that safely drains any frame the native handshake
        # handoff already buffered (which would fire no fresh kevent).
        self._readable = True
        # Single-shot teardown guard: everything this connection owns (selector
        # reader, close-frame protocol, telemetry, native fd+registry release)
        # is released exactly once, by finalize().
        self._finalized = False
        self._close_frame_sent = False
        # The close handshake. `_close_code` is what a receive ends with once
        # this side has closed (the code it sent, or why the peer was dropped);
        # `_close_sent_monotonic` (monotonic) starts the bound the peer has to answer
        # this side's close frame in; `_peer_gone` means there is no peer left
        # to answer (dropped on a dead or stalled transport); `_closing` is the
        # close() in progress, which a second close() and the handler wrapper
        # wait for instead of releasing the connection under it.
        self._close_code = 1000
        self._close_sent_monotonic: float | None = None
        self._peer_gone = False
        self._closing: asyncio.Future[None] | None = None

    # ── Lifetime: this object owns every resource tied to the connection and
    # releases them as a unit via finalize(). The handler wrapper drives it as
    # a context manager (`with ws:`), so no caller has to remember to release
    # the reader, reconcile telemetry, and free the native connection in
    # separate places — the object knows its own lifetime. ───────────────────

    def __enter__(self) -> ZigWebSocket:
        return self

    def __exit__(self, *exc_info) -> None:
        self.finalize()

    # ── Handshake metadata ──────────────────────────────────────────────────
    #
    # A WebSocket handshake is an HTTP request, so everything an HTTP handler
    # can read off one is decidable here too. These parse lazily: a handler
    # that never asks pays nothing, and the parsers are the SAME ones Request
    # uses, so a cookie or a query string cannot mean one thing over HTTP and
    # another over a WebSocket.

    @property
    def query_params(self) -> dict[str, list[str]]:
        """Query string parsed into a dict of lists, blanks kept."""
        if self._query_params is None:
            self._query_params = _parse_handshake_query(self.query_string)
        return self._query_params

    def query(self, key: str, default: str | None = None) -> str | None:
        """First value for a query parameter, or `default`."""
        values = self.query_params.get(key)
        return values[0] if values else default

    @property
    def cookies(self) -> dict[str, str]:
        """Cookie header parsed with the same hardened parser Request uses."""
        if self._cookies is None:
            self._cookies = handshake_cookies(self.headers)
        return self._cookies

    @property
    def peer_ip(self) -> str:
        """The socket peer address, ignoring every header.

        This is the only address an attacker cannot spoof (short of spoofing at
        the TCP layer). ``client_ip`` falls back to it whenever forwarding
        headers are not trusted.
        """
        return self._peer[0] if self._peer else "127.0.0.1"

    @property
    def peer_port(self) -> int:
        """The socket peer's port, 0 when the address was unavailable."""
        return self._peer[1] if self._peer else 0

    @property
    def client_ip(self) -> str:
        """Best-effort real client IP, resistant to X-Forwarded-For spoofing.

        Resolved by the SAME trusted-proxy policy ``Request.client_ip`` uses, so
        rate limits and audit entries key on one address per client regardless
        of which protocol carried the connection. A forwarding header is honored
        only when ``TRUSTED_PROXY_COUNT`` is set or the socket peer is listed in
        ``TRUSTED_PROXIES``; with neither (the default) the socket peer wins.
        """
        return resolve_client_ip(
            self.peer_ip,
            self.headers.get("x-forwarded-for"),
            self.headers.get("x-real-ip"),
        )

    def finalize(self) -> None:
        """Release everything this connection owns, exactly once (idempotent).

        Ordering matters: drop the selector registration BEFORE the native
        layer closes the fd (a stale add_reader on a reused fd would misfire),
        send a best-effort graceful close frame if the handler didn't, then
        reconcile telemetry and release the native fd + registry entry.
        """
        if self._finalized:
            return
        self._finalized = True
        if self._keepalive_handle is not None:
            self._keepalive_handle.cancel()
            self._keepalive_handle = None
        self._remove_reader()
        self._remove_writer()
        # Fail any sender still parked on backpressure so it unwinds rather than
        # awaiting a drain that will never complete once the fd is closed.
        self._wake_drain_waiters(WebSocketDisconnect(1006))
        # A receive parked on readability (another task's) ends with the close
        # now; with the reader removed nothing else would wake it before its
        # idle deadline.
        self._wake_reader(WebSocketDisconnect(self._close_code))
        if not self._close_frame_sent:
            with contextlib.suppress(Exception):
                self._close_fn(self._conn_id, 1000, "")
            self._close_frame_sent = True
        if self._accepted:
            _ws_connections_closed.inc(1)
            _ws_active_connections.dec(1)
        self._release_fn(self._conn_id)

    async def accept(self, subprotocol=None):
        # Idempotent: a double accept() must not double-count the connection
        # (the RFC handshake already completed natively before the handler ran;
        # accept() here just marks acceptance and records telemetry once).
        if self._accepted:
            return
        self._accepted = True
        _ws_connections_accepted.inc(1)
        _ws_active_connections.inc(1)
        self._start_keepalive()

    # ── Keepalive (native ping, driven from the loop) ──────────────────────────

    def _start_keepalive(self) -> None:
        if (
            self._ping_interval <= 0
            or self._fd is None
            or self._send_ping is None
            or self._keepalive_handle is not None
        ):
            return
        try:
            loop = asyncio.get_running_loop()
        # No running loop (e.g. a test double calling accept() bare) → keepalive
        # simply doesn't arm; the receive-side idle deadline still applies.
        except RuntimeError:
            return
        self._keepalive_handle = loop.call_later(
            self._ping_interval, self._keepalive_tick
        )

    def _keepalive_tick(self) -> None:
        self._keepalive_handle = None
        if self._finalized:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        # Reap a peer that has gone silent past pong_timeout. last_recv is
        # refreshed natively on EVERY inbound frame (data/ping/pong), so a chatty
        # or ponging peer never trips this — only a genuinely dead one does.
        if self._pong_timeout and self._pong_age_fn is not None:
            age = self._pong_age_fn(self._conn_id)
            if age is not None and age > self._pong_timeout:
                self._fail_keepalive()
                return
        # Proactive ping through the non-blocking send path (empty payload). A
        # ping can never HOL-block; on backpressure it buffers + drains via the
        # writer, and a stuck backlog sheds like any other send.
        res = self._send_ping(self._conn_id, b"")
        if res == _WS_WOULD_BLOCK:
            self._ensure_writer(loop)
        elif res != _WS_SENT:
            self._fail_keepalive()
            return
        self._keepalive_handle = loop.call_later(
            self._ping_interval, self._keepalive_tick
        )

    def _fail_keepalive(self) -> None:
        """Dead peer: wake a parked receive so the handler unwinds to finalize().
        A handler not currently receiving hits the disconnect on its next I/O."""
        self._mark_peer_gone(1001)
        self._wake_reader(WebSocketDisconnect(1001))

    def _wake_reader(self, exc: WebSocketDisconnect) -> None:
        """End the receive parked on readability, if any, with ``exc``."""
        fut = self._readable_fut
        if fut is not None and not fut.done():
            fut.set_exception(exc)

    def _remove_reader(self) -> None:
        if self._reader_active and self._fd is not None:
            with contextlib.suppress(Exception):
                asyncio.get_running_loop().remove_reader(self._fd)
            self._reader_active = False

    async def close(self, code=1000, reason=""):
        """Close the connection: send the close frame, wait for the peer's
        (at most :data:`SHUTDOWN_CLOSE_GRACE_S`), then release it.

        A receive parked on this connection in another task ends at once with
        ``WebSocketDisconnect(code)``, and so does every receive after it.
        Waiting for the peer's close frame before the release is what ends the
        TCP connection with FIN: released with that frame unread, the kernel
        answers it with RST. A peer that never answers is released at the
        bound. A second close() waits for the first; after the release it
        returns at once.
        """
        # Validate before the idempotency check so a bad code is always an error
        # the caller sees, not something that depends on whether this connection
        # happens to be closed already.
        reason = validate_close(code, reason)
        if self._finalized:
            return
        if self._closing is not None:
            await asyncio.shield(self._closing)
            return
        closing = asyncio.get_running_loop().create_future()
        self._closing = closing
        try:
            if not self._close_frame_sent:
                # Best effort: a transport that cannot take the frame is
                # released all the same.
                with contextlib.suppress(Exception):
                    self._send_close(code, reason)
            await self._await_peer_close()
        finally:
            # The single teardown path: it sees the frame was sent and does
            # not repeat it, and wakes anything still parked on the connection.
            self.finalize()
            if not closing.done():
                closing.set_result(None)

    def going_away(self) -> None:
        """Tell the peer this server is going away: a close frame with 1001
        and the reason ``shutdown``, without releasing the connection.

        The handler keeps running until the peer answers: its next receive
        (or the one it is parked in) reads on to the peer's close and then ends
        with ``WebSocketDisconnect(1001)``, and the handler wrapper then
        releases the connection. :func:`serve_until_shutdown` sends it when
        the server begins shutting down. Once only; nothing after a close frame
        was sent.
        """
        if self._finalized or self._close_frame_sent:
            return
        self._send_close(GOING_AWAY_CLOSE_CODE, SHUTDOWN_REASON)

    def _send_close(self, code: int, reason: str) -> None:
        """Put this side's close frame on the wire, once, and start the bound
        the peer has to answer it in."""
        self._close_frame_sent = True
        self._close_code = code
        self._close_sent_monotonic = time.monotonic()
        self._close_fn(self._conn_id, code, reason)

    async def _await_peer_close(self) -> None:
        """Read until the peer's close frame -- or the end of its stream --
        arrives, at most :data:`SHUTDOWN_CLOSE_GRACE_S` after this side's close
        frame was sent, so the release that follows ends with FIN.

        Nothing to wait for when this side sent no close frame, or the peer is
        gone. A receive parked in another task ends first: this wait takes the
        connection's reader over.
        """
        sent_at = self._close_sent_monotonic
        if self._finalized or self._peer_gone or sent_at is None:
            return
        self._wake_reader(WebSocketDisconnect(self._close_code))
        deadline = sent_at + SHUTDOWN_CLOSE_GRACE_S
        loop = asyncio.get_running_loop()
        while not self._read_close(self._conn_id):
            remaining = deadline - time.monotonic()
            if remaining <= 0 or self._fd is None:
                return
            try:
                await self._wait_readable_for(loop, remaining)
            # The bound passed, or the connection was dropped meanwhile: the
            # release goes ahead either way.
            except WebSocketDisconnect, NotImplementedError:
                return

    async def _settle_close(self) -> None:
        """Before the handler wrapper releases the connection, finish a close
        this side began: wait for a close() in progress, or for the peer's
        answer to :meth:`going_away`."""
        if self._closing is not None:
            await asyncio.shield(self._closing)
            return
        await self._await_peer_close()

    async def send_text(self, text: str):
        await self._send_frame(_WS_OP_TEXT, text.encode("utf-8"))
        _ws_messages_sent.inc(1)

    async def send_json(self, data):
        # fast_json_dumps returns UTF-8 bytes from our own JSON encoder, so the
        # payload is guaranteed valid UTF-8 — send it straight as a text frame
        # without decode()/re-encode. One encode, zero decode.
        await self._send_frame(_WS_OP_TEXT, fast_json_dumps(data))
        _ws_messages_sent.inc(1)

    async def send_bytes(self, data: bytes):
        await self._send_frame(_WS_OP_BINARY, data)
        _ws_messages_sent.inc(1)

    # ── Non-blocking send path (head-of-line-blocking fix) ─────────────────────
    #
    # A send never issues a blocking syscall on the (shared) loop thread. The
    # native _ws_try_send does a SINGLE MSG_DONTWAIT send and buffers any
    # remainder; on backpressure we register the loop's own selector writer
    # (add_writer) and the await yields until the backlog drains — exactly
    # mirroring the receive path (add_reader). One slow/zero-window consumer
    # cannot stall the other connections multiplexed on the loop. A backlog
    # past the native high-water mark sheds that consumer (close 1013) instead of
    # buffering without bound.

    def _blocking_send(self, opcode: int, data: bytes) -> None:
        """Fallback for an unavailable fd: the synchronous native send. Retains
        correctness at the cost of HOL-blocking when the non-blocking path
        cannot be driven from a selector."""
        if opcode == _WS_OP_BINARY:
            self._send_binary(self._conn_id, data)
        else:
            self._native_send_text_bytes(self._conn_id, data)

    def _handle_send_result(self, res: int) -> bool:
        """Map a native SendResult to control flow. Returns True if the caller
        must wait for the backlog to drain (WOULD_BLOCK); raises on shed/closed."""
        if res == _WS_SENT:
            return False
        if res == _WS_WOULD_BLOCK:
            return True
        # A slow consumer past the high-water mark, or a broken transport: both
        # force-drop this connection. Suppress the blocking graceful close frame
        # (the peer is unreachable/stalled — it would just block); the fd close
        # in finalize() is the teardown. 1013 = "try again later" for shed.
        code = 1013 if res == _WS_SHED else 1006
        self._mark_peer_gone(code)
        raise WebSocketDisconnect(code)

    async def _send_frame(self, opcode: int, data: bytes) -> None:
        if self._try_send is None or self._fd is None:
            self._blocking_send(opcode, data)
            return
        if not self._handle_send_result(self._try_send(self._conn_id, opcode, data)):
            return
        # WOULD_BLOCK: the frame is already buffered natively — wait until the
        # backlog drains before returning, applying backpressure to this caller
        # without blocking the loop or reordering frames.
        await self._drain()

    def _send_text_bytes(self, data: bytes) -> None:
        """Internal fast path: emit a TEXT frame from already-UTF-8 bytes.

        Used by send_json and the channels/realtime fan-out, which pass payloads
        straight from our own JSON encoder — the bytes are known-valid UTF-8, so
        this deliberately does NOT re-validate. It is underscore-internal
        precisely because it trusts the caller; there is no public bytes→TEXT
        entry point that could emit an RFC 6455-violating frame from arbitrary
        user bytes.

        SYNCHRONOUS + fire-and-forget: the fan-out callers invoke it without
        awaiting, so on backpressure it hands the buffered frame to the selector
        writer to drain in the background rather than awaiting here. Degrades to
        the blocking send when there is no selector to drive the drain.
        """
        loop = None
        if self._try_send is not None and self._fd is not None:
            try:
                loop = asyncio.get_running_loop()
            # No running loop on this thread → can't drive add_writer; use the
            # blocking path so the frame still goes out.
            except RuntimeError:
                loop = None
        if loop is not None:
            res = self._try_send(self._conn_id, _WS_OP_TEXT, data)
            if res == _WS_WOULD_BLOCK:
                # Buffered natively; drain in the background (no await).
                self._ensure_writer(loop)
            elif res != _WS_SENT:
                self._handle_send_result(res)  # raises (shed/closed)
        else:
            self._blocking_send(_WS_OP_TEXT, data)
        _ws_messages_sent.inc(1)

    def _mark_peer_gone(self, code: int) -> None:
        """The peer is unreachable/stalled: suppress finalize()'s blocking
        graceful close frame (it would just block on the dead/full socket) and
        the wait for a close it will not send; the fd close (RST/FIN) is the
        only teardown that won't stall the loop. Receives end with ``code``."""
        self._close_frame_sent = True
        self._peer_gone = True
        self._close_code = code

    def _on_writable(self) -> None:
        """Selector says the socket has send capacity — flush the backlog."""
        res = self._flush_send(self._conn_id)
        if res == _WS_WOULD_BLOCK:
            return  # more remains; stay registered, wait for the next writable
        self._remove_writer()
        if res == _WS_CLOSED:
            self._mark_peer_gone(1006)
            self._wake_drain_waiters(WebSocketDisconnect(1006))
        else:  # _WS_SENT — fully drained
            self._wake_drain_waiters(None)

    def _wake_drain_waiters(self, exc: BaseException | None) -> None:
        waiters, self._drain_waiters = self._drain_waiters, []
        for fut in waiters:
            if not fut.done():
                if exc is None:
                    fut.set_result(None)
                else:
                    fut.set_exception(exc)

    def _ensure_writer(self, loop: asyncio.AbstractEventLoop) -> None:
        if not self._writer_active and self._fd is not None:
            loop.add_writer(self._fd, self._on_writable)
            self._writer_active = True

    def _remove_writer(self) -> None:
        if self._writer_active and self._fd is not None:
            with contextlib.suppress(Exception):
                asyncio.get_running_loop().remove_writer(self._fd)
            self._writer_active = False

    async def _drain(self) -> None:
        """Suspend until the outbound backlog fully drains (bounded by the idle
        deadline so a stalled peer can't park the sender forever)."""
        loop = asyncio.get_running_loop()
        self._ensure_writer(loop)
        fut = loop.create_future()
        self._drain_waiters.append(fut)
        try:
            if self._idle_timeout is None:
                await fut
            else:
                await asyncio.wait_for(fut, self._idle_timeout)
        except TimeoutError:
            self._mark_peer_gone(1001)
            raise WebSocketDisconnect(1001) from None
        finally:
            # Whether we drained, errored, or timed out, this waiter is done.
            with contextlib.suppress(ValueError):
                self._drain_waiters.remove(fut)

    def _on_readable(self) -> None:
        # The kernel says the fd is readable — record it so _recv_one will attempt
        # a recv, and wake any receive currently parked on readability.
        self._readable = True
        fut = self._readable_fut
        if fut is not None and not fut.done():
            fut.set_result(None)

    async def _wait_readable(self, loop: asyncio.AbstractEventLoop) -> None:
        """Suspend until the connection's socket has data to read, bounded by
        the receive-side idle deadline."""
        await self._wait_readable_for(loop, self._idle_timeout)

    async def _wait_readable_for(
        self, loop: asyncio.AbstractEventLoop, timeout: float | None
    ) -> None:
        """Suspend until the connection's socket has data to read, at most
        ``timeout`` seconds (None: no bound); past it, WebSocketDisconnect(1001).

        The reader callback is registered once per connection (not once
        per message) and left in place — kqueue/epoll are level-triggered,
        so it's safe for the callback to fire as a no-op between waits
        (e.g. if data races in before the next receive_text() call starts);
        we only ever pay the add_reader/remove_reader syscalls once per
        connection instead of twice per message.
        """
        if not self._reader_active:
            loop.add_reader(self._fd, self._on_readable)
            self._reader_active = True
        fut = loop.create_future()
        self._readable_fut = fut
        try:
            if timeout is None:
                await fut
            else:
                # Bound the wait: a half-open peer (gone without FIN) never makes
                # the fd readable, so an unbounded await would leak this coroutine
                # + fd + native connection forever. On the deadline, surface a
                # disconnect so the handler unwinds and finalize() reclaims them.
                try:
                    await asyncio.wait_for(fut, timeout)
                except TimeoutError:
                    raise WebSocketDisconnect(1001) from None
        finally:
            # Only this wait's own future: a woken receive must not unset the
            # one a close's wait registered after it.
            if self._readable_fut is fut:
                self._readable_fut = None

    async def _recv_one(self) -> str | bytes:
        """Return the next frame, preferring the non-blocking add_reader
        path (no thread-hop) over the executor-based blocking recv.

        `_ws_try_recv` never blocks (single MSG_DONTWAIT attempt), so it's
        safe to call directly from the event loop thread. It returns
        `False` when no complete frame is available yet — wait for
        readability and retry — or `None` on disconnect.

        Once this side has closed (close(), the release, a dropped peer) a
        receive ends with ``WebSocketDisconnect`` carrying the close code,
        parked or not. After :meth:`going_away` it reads on to the peer's
        close frame and ends there.
        """
        if self._fd is not None:
            loop = asyncio.get_running_loop()
            while True:
                if self._finalized or self._peer_gone or self._closing is not None:
                    raise WebSocketDisconnect(self._close_code)
                if self._close_frame_sent:
                    # Going away: only the peer's close can still come.
                    if self._read_close(self._conn_id):
                        raise WebSocketDisconnect(self._close_code)
                elif self._readable:
                    result = self._try_recv(self._conn_id)
                    if result is None:
                        # Disconnect. Teardown (including selector-reader removal
                        # before the fd is closed/reused) is owned by finalize(),
                        # which the handler wrapper runs synchronously as this
                        # exception unwinds — there is no await in between, so the
                        # stale-reader window never opens.
                        raise WebSocketDisconnect(1000)
                    if result is not False:
                        # A frame (from the kernel or an already-buffered batch).
                        # Leave _readable True: more frames may be buffered, and
                        # they must drain without waiting on the kernel.
                        return result
                    # EAGAIN: no complete frame buffered and the kernel would
                    # block. Clear the gate so we wait for the reader callback
                    # rather than re-issuing an optimistic recv on the next turn.
                    self._readable = False
                try:
                    await self._wait_readable(loop)
                    continue
                except NotImplementedError:
                    # Loop doesn't support add_reader — fall back permanently.
                    self._remove_reader()
                    self._fd = None
                    break

        if self._finalized or self._close_frame_sent:
            raise WebSocketDisconnect(self._close_code)
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(
            _ws_recv_executor(), self._recv, self._conn_id
        )
        if result is None:
            raise WebSocketDisconnect(1000)
        return result

    async def receive(self) -> str | bytes:
        """Receive the next message, preserving its frame type: ``str`` for a
        text frame, ``bytes`` for a binary frame. Use this for mixed-type
        protocols; use receive_text()/receive_bytes() when you want a
        guaranteed type. Raises WebSocketDisconnect when the peer closes."""
        return await self._recv_one()

    async def receive_text(self) -> str:
        """Receive the next message as ``str`` (a binary frame is decoded as
        UTF-8)."""
        msg = await self._recv_one()
        return msg if isinstance(msg, str) else msg.decode("utf-8")

    async def receive_bytes(self) -> bytes:
        """Receive the next message as ``bytes`` (a text frame is encoded as
        UTF-8)."""
        msg = await self._recv_one()
        return msg if isinstance(msg, bytes) else msg.encode("utf-8")

    async def receive_json(self) -> Any:
        return fast_json_loads(await self._recv_one())

    async def iter_text(self):
        """Async-iterate messages as ``str`` until the peer disconnects."""
        while True:
            try:
                yield await self.receive_text()
            except WebSocketDisconnect:
                return

    async def iter_bytes(self):
        """Async-iterate messages as ``bytes`` until the peer disconnects."""
        while True:
            try:
                yield await self.receive_bytes()
            except WebSocketDisconnect:
                return

    async def iter_json(self):
        while True:
            try:
                yield fast_json_loads(await self._recv_one())
            except WebSocketDisconnect:
                return


async def serve_until_shutdown(
    ws: ZigWebSocket, handler: Callable[[ZigWebSocket], Awaitable[None]]
) -> None:
    """Run ``handler(ws)``; when the server begins shutting down, close the
    connection with 1001 (going away) instead of holding the shutdown.

    On SIGTERM the native server calls ``SERVER_SHUTDOWN.begin``
    (:mod:`hyperdjango.shutdown`) after it stops accepting and before it
    drains, and its drain waits for every open WebSocket. So a connection
    open then is told it is going away (:meth:`ZigWebSocket.going_away`);
    its handler ends when the peer answers with its close, and one still
    running :data:`SHUTDOWN_CLOSE_GRACE_S` later is cancelled. Either way the
    handler wrapper's ``with ws:`` releases the connection.

    Every close this side begins ends with the peer's close frame read before
    that release (bounded the same way), so the TCP connection ends with FIN:
    a handler that returns is closed 1000 through :meth:`ZigWebSocket.close`,
    and a close in progress or the answer to going away is waited for.

    The handler's own outcome — a return, ``WebSocketDisconnect``, any other
    exception — is this call's, so the wrappers treat it exactly as they treat
    a bare ``handler(ws)``. A handler cancelled at the bound returns quietly.
    """
    shutdown = SERVER_SHUTDOWN.waiter()
    serving = asyncio.ensure_future(handler(ws))
    try:
        await asyncio.wait((serving, shutdown), return_when=asyncio.FIRST_COMPLETED)
        if not serving.done():
            ws.going_away()
            await asyncio.wait((serving,), timeout=SHUTDOWN_CLOSE_GRACE_S)
            if not serving.done():
                serving.cancel()
                # Waits for the handler to unwind without raising its
                # cancellation here (this task itself was not cancelled).
                await asyncio.wait((serving,))
        if not serving.cancelled() and serving.exception() is None:
            await ws.close()
            return
        await ws._settle_close()
        if serving.cancelled():
            return
        serving.result()
    except asyncio.CancelledError:
        # This wrapper was cancelled (its loop is going away): the handler
        # goes with it.
        serving.cancel()
        raise
    finally:
        SERVER_SHUTDOWN.forget(shutdown)


class WebSocket:
    """WebSocket connection wrapper for ASGI.

    Supports subprotocol negotiation and extension awareness.
    """

    def __init__(self, scope: dict[str, Any], receive, send):
        self.scope = scope
        self._receive = receive
        self._send = send
        # Who the route's upgrade guard admitted this connection as (set by
        # HyperApp._handle_websocket, as the native server hands it to
        # ZigWebSocket), or None.
        self.user: SessionUser | KeyPrincipal | None = None
        self.path: str = scope.get("path", "/")
        raw_headers = scope.get("headers", [])
        self.headers: dict[str, str] = {
            (k.decode("latin-1") if isinstance(k, bytes) else k): (
                v.decode("latin-1") if isinstance(v, bytes) else v
            )
            for k, v in raw_headers
        }
        # The Latin-1 image of the raw octets, as the native path and ASGI HTTP
        # hold it: a strict decode here raised on a raw 0xFF during
        # construction, on this backend only.
        self.query_string: str = scope.get("query_string", b"").decode("latin-1")
        # Mirrors of the native connection's handshake metadata, read off the
        # ASGI scope so a handler reads the same four attributes on either
        # backend. `path_params` is filled by the app's WebSocket router before
        # the handler runs (see HyperApp._handle_websocket).
        self.path_params: dict[str, str | int | float | bool] = scope.get(
            "path_params", {}
        )
        self._query_params: dict[str, list[str]] | None = None
        self._cookies: dict[str, str] | None = None
        self._accepted: bool = False
        self._closed: bool = False

        # Subprotocol negotiation — client's requested protocols
        self.requested_subprotocols: list[str] = [
            p.strip() for p in scope.get("subprotocols", [])
        ] or self._parse_subprotocols()
        self.accepted_subprotocol: str | None = None

        # Extension awareness
        self.extensions: dict[str, dict[str, str]] = scope.get("extensions", {})

    def _parse_subprotocols(self) -> list[str]:
        """Parse Sec-WebSocket-Protocol from headers."""
        proto_header = self.headers.get("sec-websocket-protocol", "")
        if not proto_header:
            return []
        return [p.strip() for p in proto_header.split(",") if p.strip()]

    # ── Handshake metadata (mirrors ZigWebSocket) ───────────────────────────

    @property
    def query_params(self) -> dict[str, list[str]]:
        """Query string parsed into a dict of lists, blanks kept."""
        if self._query_params is None:
            self._query_params = _parse_handshake_query(self.query_string)
        return self._query_params

    def query(self, key: str, default: str | None = None) -> str | None:
        """First value for a query parameter, or `default`."""
        values = self.query_params.get(key)
        return values[0] if values else default

    @property
    def cookies(self) -> dict[str, str]:
        """Cookie header parsed with the same hardened parser Request uses."""
        if self._cookies is None:
            self._cookies = handshake_cookies(self.headers)
        return self._cookies

    @property
    def peer_ip(self) -> str:
        """The socket peer address from the ASGI scope, ignoring all headers."""
        client = self.scope.get("client")
        return client[0] if client else "127.0.0.1"

    @property
    def peer_port(self) -> int:
        """The socket peer's port, 0 when the scope carries no client address."""
        client = self.scope.get("client")
        return client[1] if client else 0

    @property
    def client_ip(self) -> str:
        """Best-effort real client IP — the same policy Request.client_ip uses."""
        return resolve_client_ip(
            self.peer_ip,
            self.headers.get("x-forwarded-for"),
            self.headers.get("x-real-ip"),
        )

    @property
    def has_compression(self) -> bool:
        """Check if permessage-deflate was negotiated."""
        return "permessage-deflate" in self.extensions

    async def accept(self, subprotocol: str | None = None):
        """Accept the WebSocket connection.

        Args:
            subprotocol: Selected subprotocol from client's requested list.
                Should be one of self.requested_subprotocols.
        """
        if self._accepted:  # idempotent (matches ZigWebSocket)
            return
        msg: dict[str, Any] = {"type": "websocket.accept"}
        if subprotocol:
            msg["subprotocol"] = subprotocol
            self.accepted_subprotocol = subprotocol
        await self._send(msg)
        self._accepted = True

    async def close(self, code: int = 1000, reason: str = ""):
        """Close the WebSocket connection (idempotent)."""
        # Same validation as the native backend, so an application behaves
        # identically on both rather than violating the protocol on one.
        reason = validate_close(code, reason)
        if self._closed:
            return
        self._closed = True
        await self._send(
            {
                "type": "websocket.close",
                "code": code,
                "reason": reason,
            }
        )

    async def receive_raw(self) -> dict[str, str | bytes]:
        """Receive the raw ASGI event dict (ASGI backend only, low-level).

        Prefer the unified receive()/receive_text()/receive_bytes()."""
        return await self._receive()

    async def _receive_message(self) -> str | bytes:
        """Next message payload, type-preserving (str=text, bytes=binary).
        Raises WebSocketDisconnect on close. Shared by the typed receivers so
        this backend matches ZigWebSocket's semantics exactly."""
        msg = await self._receive()
        if msg.get("type") == "websocket.disconnect":
            raise WebSocketDisconnect(msg.get("code", 1000))
        text = msg.get("text")
        return text if text is not None else msg.get("bytes", b"")

    async def receive(self) -> str | bytes:
        """Type-preserving receive: str for a text frame, bytes for a binary
        frame. Raises WebSocketDisconnect on close."""
        return await self._receive_message()

    async def receive_text(self) -> str:
        """Receive as str (a binary frame is UTF-8 decoded)."""
        msg = await self._receive_message()
        return msg if isinstance(msg, str) else msg.decode("utf-8")

    async def receive_bytes(self) -> bytes:
        """Receive as bytes (a text frame is UTF-8 encoded)."""
        msg = await self._receive_message()
        return msg if isinstance(msg, bytes) else msg.encode("utf-8")

    async def receive_json(self) -> Any:
        """Receive and parse a JSON message."""
        return fast_json_loads(await self._receive_message())

    async def send_text(self, data: str):
        """Send a text message."""
        await self._send({"type": "websocket.send", "text": data})

    async def send_bytes(self, data: bytes):
        """Send a binary message."""
        await self._send({"type": "websocket.send", "bytes": data})

    async def send_json(self, data: Any):
        """Send a JSON message."""
        await self.send_text(fast_json_dumps(data).decode())

    async def iter_text(self):
        """Async iterator for text messages."""
        while True:
            try:
                yield await self.receive_text()
            except WebSocketDisconnect:
                return

    async def iter_bytes(self):
        """Async iterator for binary messages (matches ZigWebSocket)."""
        while True:
            try:
                yield await self.receive_bytes()
            except WebSocketDisconnect:
                return

    async def iter_json(self):
        """Async iterator for JSON messages."""
        while True:
            try:
                yield await self.receive_json()
            except WebSocketDisconnect:
                return


class WebSocketDisconnect(Exception):
    """Raised when a WebSocket client disconnects."""

    def __init__(self, code: int = 1000):
        self.code = code
        super().__init__(f"WebSocket disconnected with code {code}")


#: RFC 6455 §7.4.1: "data within a message that was not consistent with the
#: type of the message (e.g., non-UTF-8 data within a text message)" — the
#: code the native frame reader already closes with for non-UTF-8 text.
QUERY_REFUSED_CLOSE_CODE = 1007


class WebSocketQueryRefused(ValueError):
    """The handshake's query string does not decode to UTF-8 text.

    Raised from ``query_params`` / ``query()``. The query is parsed lazily,
    after the 101, so there is no HTTP status left to answer with; every
    serving path closes the connection with :data:`QUERY_REFUSED_CLOSE_CODE`
    instead of treating the client's bytes as a handler failure (1011).
    """

    def __init__(self, reason: str):
        self.reason = reason
        ValueError.__init__(self, f"Query string is not valid UTF-8 ({reason}).")


def handshake_cookies(headers: dict[str, str]) -> dict[str, str]:
    """A handshake's ``Cookie`` header, parsed by the one cookie parser.

    ``native.parse_cookies`` is what ``Request.cookies`` reads through, so a
    cookie means the same thing over HTTP, on a live WebSocket (``ws.cookies``)
    and to the pre-upgrade guard, which has only the header mapping.
    """
    header = headers.get("cookie", "")
    return parse_cookies(header) if header else {}


def _parse_handshake_query(query_string: str) -> dict[str, list[str]]:
    """The one query-string parser, with its UTF-8 refusal as a WebSocket error."""
    try:
        return parse_query_string(query_string.encode("latin-1"))
    except UnicodeDecodeError as exc:
        raise WebSocketQueryRefused(exc.reason) from exc
