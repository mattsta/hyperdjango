# WebSockets

A WebSocket handshake is an HTTP request, and HyperDjango treats it as one: the
path resolves through the same radix trie the HTTP routes use, and the handler
reads the same request metadata an HTTP handler reads — captured path
parameters, query parameters, cookies, and a client IP resolved by the same
trusted-proxy policy.

```python
@app.websocket("/ws/room/{rid:int}")
async def room(ws):
    await ws.accept()
    room_id = ws.path_params["rid"]  # an int, not "42"
    async for msg in ws.iter_text():
        await ws.send_text(f"[{room_id}] {msg}")
```

## Route patterns

WebSocket patterns take everything HTTP patterns take:

| Pattern              | Matches          | `ws.path_params`    |
| -------------------- | ---------------- | ------------------- |
| `/ws/echo`           | `/ws/echo`       | `{}`                |
| `/ws/chat/{room}`    | `/ws/chat/lobby` | `{"room": "lobby"}` |
| `/ws/room/{rid:int}` | `/ws/room/42`    | `{"rid": 42}`       |
| `/ws/tail/*rest`     | `/ws/tail/a/b/c` | `{"rest": "a/b/c"}` |

Converters are `int`, `float`, `bool` and `str` (the default), and they are
enforced at the handshake. `/ws/room/abc` against `{rid:int}` is a **404 written
before the 101** — the same answer an unregistered path gets. Handing a handler a
value its own route declaration rules out would be worse than not matching.

A static segment beats a parameter segment, so `/ws/chat/lobby` and
`/ws/chat/{room}` can coexist and the literal room wins.

The handler is always called with exactly one argument, the connection:

```python
@app.websocket("/ws/chat/{room}")
async def chat(ws):  # not (ws, room)
    room = ws.path_params["room"]
```

A malformed pattern is refused at registration with the typo named
(`unclosed '{'`, `empty parameter name`, `wildcard needs a name`), not silently
reinterpreted as a literal segment.

## Connection metadata

Every accessor below exists on both backends — the native Zig server and the
ASGI `WebSocket` — and parses lazily, so a handler that never asks pays nothing.

| Attribute                | Type                                     | Notes                                                    |
| ------------------------ | ---------------------------------------- | -------------------------------------------------------- |
| `ws.path`                | `str`                                    | The request path as sent.                                |
| `ws.path_params`         | `dict[str, str \| int \| float \| bool]` | Captured segments, converted.                            |
| `ws.query_string`        | `str`                                    | The raw query string.                                    |
| `ws.query_params`        | `dict[str, list[str]]`                   | Parsed, blanks kept.                                     |
| `ws.query(key, default)` | `str \| None`                            | First value for a key.                                   |
| `ws.headers`             | `dict[str, str]`                         | Lower-cased handshake headers.                           |
| `ws.cookies`             | `dict[str, str]`                         | Parsed with the same hardened parser `Request` uses.     |
| `ws.peer_ip`             | `str`                                    | The socket peer — the one address a client cannot spoof. |
| `ws.peer_port`           | `int`                                    | The socket peer's port, `0` if unavailable.              |
| `ws.client_ip`           | `str`                                    | The trusted client address (see below).                  |

```python
@app.websocket("/ws/feed/{topic}")
async def feed(ws):
    await ws.accept()
    topic = ws.path_params["topic"]
    since = ws.query("since", "0")
    token = auth.session_cookie(ws.cookies)  # under SESSION_COOKIE_NAME
    logger.info("feed {topic} from {ip}", topic=topic, ip=ws.client_ip)
```

### client_ip and the trusted-proxy policy

`ws.client_ip` resolves through the **same** policy `Request.client_ip` uses, so
a client cannot get a different identity by connecting over a WebSocket instead
of making a request. `X-Forwarded-For` and `X-Real-IP` are attacker-controlled
unless the connection really passed through a proxy you trust, so they are
honored only when:

- `TRUSTED_PROXY_COUNT` is greater than 0 (you run N reverse-proxy hops), or
- the socket peer is listed in `TRUSTED_PROXIES`.

With neither configured (the default), `ws.client_ip == ws.peer_ip`. Use
`client_ip` for rate limiting and audit entries; use `peer_ip` when you
specifically want the unspoofable socket address.

## The connection API

The handler's `ws` is a `hyperdjango.websocket.ZigWebSocket` on the native
server and a `hyperdjango.websocket.WebSocket` under an ASGI server. Both carry
the same methods with the same meaning, so a handler is written once:

| Method                               | Returns                         | Notes                                                                                     |
| ------------------------------------ | ------------------------------- | ----------------------------------------------------------------------------------------- |
| `await ws.accept(subprotocol=None)`  | `None`                          | Idempotent: a second call does nothing.                                                   |
| `await ws.send_text(text)`           | `None`                          | One text frame (`str`).                                                                   |
| `await ws.send_bytes(data)`          | `None`                          | One binary frame (`bytes`).                                                               |
| `await ws.send_json(data)`           | `None`                          | Serialized by the native JSON writer, sent as a text frame.                               |
| `await ws.receive()`                 | `str \| bytes`                  | Keeps the frame type: `str` for text, `bytes` for binary.                                 |
| `await ws.receive_text()`            | `str`                           | A binary frame is decoded as UTF-8.                                                       |
| `await ws.receive_bytes()`           | `bytes`                         | A text frame is encoded as UTF-8.                                                         |
| `await ws.receive_json()`            | the parsed value                | Parsed by the native JSON parser.                                                         |
| `async for m in ws.iter_text()`      | `str` per message               | Also `iter_bytes()` and `iter_json()`. Each ends quietly when the peer disconnects.       |
| `await ws.close(code=1000, reason="")` | `None`                        | Validated on both backends (see [Closing a connection](#closing-a-connection)).           |

Every `receive*` raises `hyperdjango.websocket.WebSocketDisconnect` when the
connection ends; its `code` attribute is the close code. The `iter_*`
iterators catch it and stop, which is why the echo loop at the top of this page
needs no `try`.

```python
from hyperdjango.websocket import WebSocketDisconnect


@app.websocket("/ws/rpc")
async def rpc(ws):
    await ws.accept()
    try:
        while True:
            msg = await ws.receive_json()
            if msg.get("op") == "bye":
                await ws.close(1000, "done")
                return
            await ws.send_json({"echo": msg})
    except WebSocketDisconnect as exc:
        logger.info("rpc peer left with {code}", code=exc.code)
```

**Subprotocols.** Under ASGI, `ws.requested_subprotocols` lists what the
client offered in `Sec-WebSocket-Protocol`, and `accept(subprotocol="chat")`
answers with one of them (recorded on `ws.accepted_subprotocol`). On the native
server the 101 is written before the handler runs: it echoes the first token
the client offered, exactly as sent, and `accept()`'s `subprotocol` argument
has nothing left to choose. A token longer than 256 bytes cannot be echoed
whole, so it is refused with a `400` before the upgrade.

**Backpressure (native).** A send never blocks the event loop: what the socket
will not take at once is buffered natively, and the `await` returns once the
buffer has drained. A consumer that stops reading lets the buffer grow to
`WS_SEND_HIGH_WATER`; past it the connection is dropped and the send raises
`WebSocketDisconnect(1013)`. A send on a broken transport raises
`WebSocketDisconnect(1006)`.

**ASGI-only extras.** `ws.extensions` holds the extensions the ASGI server
negotiated, `ws.has_compression` says whether that includes
`permessage-deflate`, and `await ws.receive_raw()` returns the raw ASGI event.

## Pre-upgrade guards

`guard=` refuses a connection **before** the handshake, so a denial is an HTTP
status every proxy and rate limiter in the path can see rather than a completed
101 followed by a close frame nobody upstream watches for. The guard is called
synchronously with `(path, query_string, headers, path_params)`:

```python
from hyperdjango.guard import Require, websocket_upgrade_guard


def owns_the_room(path, query_string, headers, path_params) -> int:
    return 0 if path_params["rid"] in open_rooms else 403


@app.websocket("/ws/room/{rid:int}", guard=owns_the_room)
async def room(ws): ...


@app.websocket(
    "/ws/chat",
    guard=websocket_upgrade_guard(auth, Require.authenticated()),
)
async def chat(ws): ...
```

The guard sees the captured parameters because a policy on a parameterized route
is usually _about_ them — "may this user join room 42" is not answerable from the
raw path, and re-parsing it inside the guard would be a second, divergent copy of
the routing it just went through. Full details, including the fail-closed rules,
are in [HyperGuard](guard.md#websocket-guard-pre-upgrade).

**The verdict means the same thing on both serving paths.** One function,
`hyperdjango.websocket.evaluate_upgrade_guard`, reduces what a guard returns to
a status, and both backends call it: the native server is handed it in place of
the guard the route was registered with, and the ASGI backend calls it directly
before the handler can accept. `None`, `True` and `0` admit; `400`, `401`,
`403`, `404`, `429` and `503` refuse with that status; **everything else
refuses with `403`** — a raised exception (whose text is never reflected to the
peer), an `async def` guard (the gate runs where no event loop is available), a
non-integer, or a status outside that set.

**The user the guard admitted is the handler's `ws.user`.** A guard that knows
who is connecting admits with `UpgradeAdmission(user)` instead of `0`;
`websocket_upgrade_guard()` does so with the `SessionUser` the session cookie
resolved to. Handed the application's API-key middlewares
(`identities=(keys,)`), it admits a handshake with no session that presents
a key (`Authorization: Bearer`, `X-API-Key`; never the query string) as the
key's owner, and refuses a bad key `401` before the 101 (docs/guard.md). The native server keeps that object across the handshake and
hands it to the connection, and the ASGI backend sets it on its `WebSocket`,
so a handler behind the guard reads `ws.user` without resolving the session
again. A route with no guard, or a guard that admits without naming a user,
gets `ws.user is None`. The ASGI backend runs the guard off its event loop, as
the native server runs it on an accept worker, so a guard with async work to
drive (the requirement chain) runs the same on both.

Refusing over ASGI carries the guard's status when the server implements the
denial-response extension (uvicorn, hypercorn), and otherwise the close code
the platform maps that status to (`401` → `4001`, `403` → `4003`, `404` →
`4004`, `429` → `4029`, `400` → `4400`, `503` → `4503`). Either way the refusal
is status-only, like the native gate's: nothing is reflected back to a peer that
has not authenticated.

## Channel routes

`@app.channel()` bridges a route to the pub/sub channel layer. With a
parameterized pattern that is a room-per-URL feature with no wiring at all:

```python
@app.channel("/ws/room/{room}")
async def on_message(text, channel, ws):
    await channel.publish({"room": ws.path_params["room"], "text": text})
```

The channel name is derived from the **whole** pattern with each parameter
replaced by its captured value, joined with `:` — `/ws/room/alpha` is the channel
`ws:room:alpha` and `/ws/room/beta` is `ws:room:beta`, so a message published on
one is never delivered to a client on the other. Deriving it from the whole
pattern (rather than the last segment) is what keeps two routes that happen to
share a parameter value apart: `/ws/chat/{room}` and `/ws/game/{room}` would both
be `lobby` if only the last segment counted.

Name it yourself with `channel_name=`; `{param}` placeholders in that name are
substituted the same way:

```python
@app.channel("/ws/notifications/{user_id}", channel_name="notify:{user_id}")
async def on_connect(ws, channel):
    print(f"connected to {channel.name}")
```

A handler whose first parameter is named `text` is wired as the **on_message**
callback; any other signature is wired as **on_connect** and received text is
auto-published as JSON.

`@app.channel()` takes the same `guard=` `@app.websocket()` takes:

```python
@app.channel(
    "/ws/room/{room}",
    guard=websocket_upgrade_guard(auth, Require.authenticated()),
)
async def on_message(text, channel, ws):
    await channel.publish({"text": text})
```

## Handshake rejections

Every decision that can refuse a WebSocket runs while the connection is still a
plain HTTP request, so the client gets an ordinary status:

| Status                                | Cause                                                                           |
| ------------------------------------- | ------------------------------------------------------------------------------- |
| `400`                                 | Not HTTP/1.1, a malformed `Sec-WebSocket-Key`, a duplicated security header, or a `Sec-WebSocket-Protocol` token longer than 256 bytes. |
| `401` / `403` / `404` / `429` / `503` | Chosen by the route's `guard=`.                                                 |
| `404`                                 | No route matches the path, or a segment failed its converter.                   |
| `405`                                 | The request line was not a `GET`.                                               |
| `426`                                 | The client offered a `Sec-WebSocket-Version` other than 13.                     |
| `503`                                 | The configured live-connection cap is already reached.                          |

## Closing a connection

`await ws.close(code, reason)` on a native WebSocket is the whole closing
handshake: it sends the close frame, waits for the client's close frame, and
then releases the connection. Reading the client's answer before the release
is what ends the TCP connection with FIN — released with that frame unread,
the kernel answers it with a reset. A client that never answers is released
2 s after the close frame (`SHUTDOWN_CLOSE_GRACE_S`, the same bound the
shutdown uses). A handler that returns without closing is closed with 1000 the
same way.

Closing ends receiving: a receive another task of the handler is parked in
ends at once with `WebSocketDisconnect(code)`, and so does every later
receive. A second `close()` waits for the first.

Both backends check the arguments the same way
(`hyperdjango.websocket.validate_close`), before anything else, so a bad call
is an error even on a connection that is already closed:

- `code` must be one a server may put on the wire — 1000–1003, 1007–1014 — or
  in the application range 3000–4999. Anything else (1004, 1005, 1006, 1015,
  2000, …) raises `ValueError`.
- `reason` is cut to 123 bytes of UTF-8, on a character boundary: a close frame
  is a control frame (125 bytes at most), and two of those bytes are the code.

```python
await ws.close(4000, "room archived")  # application code: fine
await ws.close(1006)  # ValueError: invalid WebSocket close code 1006
```

### Close codes

The codes a connection is closed or ended with, and who decides each:

| Code   | When                                                                                                                                 |
| ------ | ------------------------------------------------------------------------------------------------------------------------------------ |
| `1000` | `close()` with no code, or a handler that returned without closing.                                                                  |
| `1001` | The server is shutting down (reason `shutdown`, see below); or the native server dropped a peer silent past `WS_PONG_TIMEOUT_SECONDS`, and the pending receive ends with `WebSocketDisconnect(1001)`. |
| `1002` | Native receive: a protocol violation — an unmasked client frame, an invalid control frame, a broken fragment sequence, a malformed close payload. |
| `1007` | Native receive: a text message that is not valid UTF-8. Both backends: a handshake query string that is not UTF-8, read through `ws.query_params` / `ws.query()` (reason `Invalid query string`). |
| `1009` | Native receive: a message larger than `WS_MAX_MESSAGE_SIZE`, measured after fragments are reassembled.                              |
| `1011` | The handler raised (reason `Internal error`, both backends); native receive could not allocate a message's buffer; the native server could not register or hand off a connection it had just upgraded. |
| `1013` | Raised by a native send when the outbound backlog passed `WS_SEND_HIGH_WATER`: the connection is dropped, not closed with a frame. |

For the native receive codes (1002, 1007, 1009, and 1011 on an allocation
failure) the server sends the close frame itself and the handler's receive ends
with `WebSocketDisconnect`; nothing in the handler has to answer them.

## Server shutdown

On SIGTERM or SIGINT the native server stops accepting and then waits for its
in-flight requests and its open WebSocket connections before the
`on_shutdown` hooks run. A connection open at that moment is not left to hold
that wait: when the shutdown begins (`hyperdjango.shutdown.SERVER_SHUTDOWN`)
it is sent a close frame with code 1001 (going away) and reason `shutdown`.
The handler's pending receive then reads the client's own close and ends with
`WebSocketDisconnect(1001)`, and the connection is released; a
handler still running 2 s later (`SHUTDOWN_CLOSE_GRACE_S`) is cancelled. This
holds in both WebSocket models (`WEBSOCKET_CONCURRENCY`), and needs no handler
code — a client reconnects on 1001 to a replica still serving.

## Settings

Set them like any other setting — in Django settings, as a `HYPER_*`
environment variable, or in `.env`. The size, ping, pong, backlog and
connection limits are handed to the native server once, when it starts; under
ASGI those limits are the ASGI server's own. `WS_ALLOWED_ORIGINS` is read by
the guards on both backends.

| Setting                         | Default                 | Meaning                                                                                                                                                  |
| ------------------------------- | ----------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `WS_MAX_MESSAGE_SIZE`           | `16777216` (16 MiB)     | Largest message the native server accepts, after fragment reassembly; a larger one is closed with 1009. 1 KiB to 1 GiB.                                  |
| `WS_PING_INTERVAL_SECONDS`      | `30`                    | Seconds between server pings on an accepted native connection. `none` turns pings off; `0` is refused.                                                   |
| `WS_PONG_TIMEOUT_SECONDS`       | `120`                   | Seconds a native peer may send nothing (no message, no pong) before it is dropped with 1001. Keep it well above the ping interval.                       |
| `WS_SEND_HIGH_WATER`            | `8388608` (8 MiB)       | Per-connection outbound backlog, in bytes; past it the native connection is dropped (the send raises `WebSocketDisconnect(1013)`).                     |
| `WS_ALLOWED_ORIGINS`            | `[]`                    | Cross-origin handshakes allowed, by exact `Origin`; `"*"` allows any. Same-origin and Origin-less (non-browser) clients are always allowed.               |
| `WEBSOCKET_MAX_CONNECTIONS`     | `10000`                 | Live WebSocket connections the native server admits; the next upgrade is refused with `503` before the 101. `none` is no limit; `0` is refused.         |
| `WEBSOCKET_HTTP_WORKER_RESERVE` | `4`                     | `thread` concurrency only: workers kept back for HTTP, so the connection cap becomes at most the resolved worker count minus this (never below 1).        |
| `WEBSOCKET_CONCURRENCY`         | `shared`                | `shared` multiplexes connections over a small event-loop pool; `thread` gives each connection a worker thread.                                           |
| `WEBSOCKET_LOOP_COUNT`          | `0`                     | Event loops in the `shared` pool; `0` picks `min(cpu, 8)`.                                                                                              |

```bash
HYPER_WS_MAX_MESSAGE_SIZE=1048576 \
HYPER_WS_PING_INTERVAL_SECONDS=20 \
HYPER_WS_ALLOWED_ORIGINS='https://app.example.com,https://admin.example.com' \
uv run hyper start --app app:app
```

`WebSocketConfig.current()` (`hyperdjango.websocket.WebSocketConfig`) reads
back the size, ping and pong values the native server is running with, and
the doctor's `observability/websocket_admission` check warns when the live
connections approach `WEBSOCKET_MAX_CONNECTIONS`.

**Where the origin policy is enforced.** `WS_ALLOWED_ORIGINS` is applied by
the authenticating paths, not by every route: `websocket_upgrade_guard()`
refuses a disallowed origin with `403` before the 101, and the post-accept
helpers (`guard_websocket()`, `ws_authenticated`) close it with 4403. A route
with no guard accepts any origin — give a route that trusts the session cookie
one of those guards.

## See also

- [HyperGuard](guard.md) — the requirement chain and both WebSocket guard forms.
- [Channels](channels.md) — the pub/sub layer `@app.channel()` bridges to.
- [Real-Time Patterns](realtime.md) — rooms, presence, notifications, LiveQuery.
