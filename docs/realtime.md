# Real-time Patterns

High-level real-time patterns built on top of `channels.py` and `websocket.py`. Production-ready abstractions for common use cases: chat rooms, live queries, connection management, rate limiting, and authentication.

All patterns are thread-safe for Python 3.15t.

```python
from hyperdjango.realtime import (
    Room,
    RoomConfig,
    RoomMember,
    RoomMessage,
    LiveQuery,
    ModelChange,
    ConnectionManager,
    ConnectionInfo,
    WebSocketRateLimiter,
    WSRateLimitConfig,
    ws_authenticated,
    ws_auth_from_query,
)
```

---

## Room

Chat/collaboration rooms with member management, roles, moderation, typing indicators, message history, and per-user rate limiting.

### RoomConfig

Configuration dataclass for rooms.

| Field                   | Type             | Default                               | Description                                                                                                                    |
| ----------------------- | ---------------- | ------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| `max_members`           | `int`            | 100                                   | Maximum concurrent members                                                                                                     |
| `history_size`          | `int`            | 100                                   | Maximum stored messages                                                                                                        |
| `require_auth`          | `bool`           | True                                  | Whether auth is required                                                                                                       |
| `allowed_message_types` | `frozenset[str]` | `{"text", "image", "file", "system"}` | Valid message types                                                                                                            |
| `rate_limit`            | `int`            | 30                                    | Messages per minute per user                                                                                                   |
| `max_message_length`    | `int`            | 65536                                 | Maximum message content length in bytes. `send_message()` raises `ValueError` if content exceeds this limit. Default is 64 KB. |

### RoomMember

Dataclass representing a room member.

| Field          | Type                | Description                             |
| -------------- | ------------------- | --------------------------------------- |
| `user_id`      | `str`               | Unique user identifier                  |
| `display_name` | `str`               | Display name in room                    |
| `role`         | `str`               | `"member"`, `"moderator"`, or `"admin"` |
| `joined_at`    | `datetime`          | When the member joined (aware, UTC)     |
| `ws`           | `WebSocket \| None` | Associated WebSocket connection         |

### RoomMessage

Dataclass representing a message in a room.

| Field          | Type    | Description                 |
| -------------- | ------- | --------------------------- |
| `id`           | `str`   | Unique message ID           |
| `room_id`      | `str`   | Room the message belongs to |
| `user_id`      | `str`   | Sender's user ID            |
| `display_name` | `str`   | Sender's display name       |
| `content`      | `str`   | Message content             |
| `message_type` | `str`   | Type of message             |
| `timestamp`    | `datetime` | When it was sent (UTC); ISO 8601 in its frame |
| `edited`       | `bool`  | Whether message was edited  |
| `deleted`      | `bool`  | Whether message was deleted |

**Methods:**

- `to_dict() -> dict[str, object]` -- Serialize to dict for transmission.

### Room class

```python
class Room:
    def __init__(self, room_id: str, layer: ChannelLayer, config: RoomConfig | None = None)
```

#### Basic usage

```python
from hyperdjango.channels import InMemoryChannelLayer
from hyperdjango.realtime import Room, RoomConfig

layer = InMemoryChannelLayer()

# Create room with custom config
config = RoomConfig(max_members=50, rate_limit=10)
room = Room("general", layer, config=config)

# Join
member = await room.join("user1", "Alice", role="admin")
member2 = await room.join("user2", "Bob")

# Send messages
msg = await room.send_message("user1", "Hello everyone!")
img_msg = await room.send_message("user1", "photo.jpg", message_type="image")

# System broadcast
await room.broadcast({"type": "system", "text": "Welcome to the room!"})

# Query members
members = room.get_members()  # list[RoomMember]
alice = room.get_member("user1")  # RoomMember | None

# History
history = room.get_history(limit=20)  # list[RoomMessage]

# Leave
await room.leave("user2")
```

#### Moderation

```python
# Kick (user can rejoin)
await room.kick("user2", reason="spam")

# Ban (user cannot rejoin until unbanned)
await room.ban("user3", reason="harassment")

# Check ban status
room.is_banned("user3")  # True

# Unban
await room.unban("user3")
```

#### Typing indicators

```python
await room.set_typing("user1", True)
typing_users = room.get_typing_users()  # ["user1"]

await room.set_typing("user1", False)
# Typing indicators auto-expire after 5 seconds
```

#### Methods reference

| Method                                                      | Returns              | Description                                                                                                    |
| ----------------------------------------------------------- | -------------------- | -------------------------------------------------------------------------------------------------------------- |
| `await join(user_id, display_name, ws=None, role="member")` | `RoomMember`         | Add member. Raises `PermissionError` if banned or full.                                                        |
| `await leave(user_id)`                                      | `bool`               | Remove member. Returns True if was present.                                                                    |
| `await send_message(user_id, content, message_type="text")` | `RoomMessage`        | Send message. Raises `PermissionError` if not member or rate limited. Raises `ValueError` if type not allowed. |
| `await broadcast(data)`                                     | `None`               | Broadcast system message to all members.                                                                       |
| `get_members()`                                             | `list[RoomMember]`   | Get all current members.                                                                                       |
| `get_member(user_id)`                                       | `RoomMember \| None` | Get member by user ID.                                                                                         |
| `get_history(limit=50)`                                     | `list[RoomMessage]`  | Get recent messages (newest last).                                                                             |
| `await kick(user_id, reason="")`                            | `bool`               | Kick user (can rejoin).                                                                                        |
| `await ban(user_id, reason="")`                             | `bool`               | Ban user (cannot rejoin).                                                                                      |
| `await unban(user_id)`                                      | `bool`               | Remove ban.                                                                                                    |
| `is_banned(user_id)`                                        | `bool`               | Check if user is banned.                                                                                       |
| `await set_typing(user_id, typing=True)`                    | `None`               | Set typing indicator.                                                                                          |
| `get_typing_users()`                                        | `list[str]`          | Get user IDs currently typing.                                                                                 |

---

## Notifications

User notifications — a persistent inbox, per-kind delivery preferences,
realtime push after commit and email through a job queue — are
[`hyperdjango.notifications`](notifications.md). The realtime half publishes on
the recipient's channel (`notification_channel(user_id, tenant_id)`), which a
socket subscribes to through a `ChannelBridge` like any other channel.

---

## LiveQuery

Subscribe to model changes and receive real-time updates. Integrates with the signal system (post_save, post_delete) to detect changes and push to subscribers.

### ModelChange

Dataclass describing a model change event.

| Field            | Type                        | Description                           |
| ---------------- | --------------------------- | ------------------------------------- |
| `model_name`     | `str`                       | Name of the model                     |
| `action`         | `str`                       | `"create"`, `"update"`, or `"delete"` |
| `pk`             | `int \| str`                | Primary key                           |
| `data`           | `dict[str, object] \| None` | Serialized fields (create/update)     |
| `changed_fields` | `list[str] \| None`         | Changed field names (update only)     |
| `timestamp`      | `datetime`                  | When it changed (UTC); ISO 8601 in the frame |

### LiveQuery class

```python
class LiveQuery:
    def __init__(self, layer: ChannelLayer)
```

#### Basic usage

```python
from hyperdjango.channels import InMemoryChannelLayer
from hyperdjango.realtime import LiveQuery

layer = InMemoryChannelLayer()
live = LiveQuery(layer)


def on_post(msg):  # msg.data is the change dict
    print(msg.data["action"], msg.data["pk"])


# Watch all changes to a model
sub_id = live.watch("Post", on_post)

# Watch with filters (only matching changes delivered)
sub_id = live.watch("Comment", on_comment, filters={"post_id": 42})

# Unwatch
live.unwatch(sub_id)
```

The callback is a plain function (a coroutine function is refused), called
on the delivering thread with the channel `Message`; hop onto an event loop
with `loop.call_soon_threadsafe` for socket work. A callback that raises is
unwatched. Filter values are JSON scalars (`str`, `int`, `float`, `bool`,
`None`) compared by equality with the change's field; a field the change does
not carry reads as `None`.

#### Delivery

Each model has one subscription on its channel (`livequery:<Model>`), so a
change published in another process through a `PgChannelLayer` is delivered
exactly like a local one. Subscriptions are indexed by their first filter
pair: a change touches every unfiltered subscription, then one bucket per
indexed field — the one keyed by the change's value of that field — and
compares only the remaining filter pairs of what it finds there. A publish
costs O(indexed fields + matching subscriptions), not O(subscriptions). The
index is read without a lock; subscribe and unwatch replace its tuples whole.

A delete announced without data (`notify_delete(model, pk)`) cannot be
matched against a filter and reaches only unfiltered subscriptions; pass the
row's last fields (`notify_delete(model, pk, instance.to_dict())`) and it
reaches exactly the filtered subscriptions the row matched.

#### One client's subscriptions

```python
with live.connection() as conn:  # one per WebSocket
    conn.watch("ChatMessage", forward, filters={"room_id": 5})
    ...  # serve the socket
# leaving the block unwatches everything conn subscribed to
```

A connection holds at most `LIVEQUERY_MAX_SUBSCRIPTIONS_PER_CONNECTION`
subscriptions (default 64); one more raises `LiveSubscriptionLimitError`,
whose message names the setting. After `close()` (or the `with` block), a
`watch` raises `LiveConnectionClosedError`.

#### Change handlers

```python
@live.on_change("Post")
async def handle_post_change(change: ModelChange):
    if change.action == "create":
        print(f"New post: {change.data['title']}")
    elif change.action == "update":
        print(f"Post {change.pk} updated fields: {change.changed_fields}")
    elif change.action == "delete":
        print(f"Post {change.pk} deleted")
```

#### Notifying changes (from signal handlers)

```python
# In your signal handler or save/delete logic:
await live.notify_create("Post", post.id, {"title": post.title, "body": post.body})
await live.notify_update("Post", post.id, {"title": post.title}, ["title"])
await live.notify_delete("Post", post.id, {"title": post.title})
```

#### Methods reference

| Method                                                      | Returns   | Description                         |
| ----------------------------------------------------------- | --------- | ----------------------------------- |
| `watch(model_name, callback, filters=None)` | `str` | Subscribe. Returns subscription ID. |
| `connection()` | `LiveConnection` | Bounded group of subscriptions for one client. |
| `unwatch(subscription_id)`                                  | `bool`    | Unsubscribe.                        |
| `on_change(model_name)`                                     | decorator | Register change handler.            |
| `await notify_create(model_name, pk, data)`                 | `None`    | Notify of creation.                 |
| `await notify_update(model_name, pk, data, changed_fields)` | `None`    | Notify of update.                   |
| `await notify_delete(model_name, pk, data=None)` | `None` | Notify of deletion. |

---

## ConnectionManager

WebSocket connection lifecycle management. Tracks all active connections, provides user-to-connection mapping, and connect/disconnect hooks.

### ConnectionInfo

Dataclass for an active connection.

| Field           | Type                | Description                                |
| --------------- | ------------------- | ------------------------------------------ |
| `connection_id` | `str`               | Unique connection ID                       |
| `user_id`       | `str \| None`       | Authenticated user ID (None for anonymous) |
| `ws`            | `WebSocket`         | The WebSocket instance                     |
| `connected_at`  | `datetime`          | When it connected (aware, UTC)             |
| `rooms`         | `set[str]`          | Rooms this connection belongs to           |
| `metadata`      | `dict[str, object]` | Custom metadata                            |

### ConnectionManager class

```python
class ConnectionManager:
    def __init__(self, layer: ChannelLayer, max_connections: int = 10000, max_metadata_keys: int = 32)
```

| Parameter           | Default | Description                                                                                                                                                                  |
| ------------------- | ------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `layer`             | --      | The channel layer for pub/sub                                                                                                                                                |
| `max_connections`   | 10000   | Maximum concurrent connections. `connect()` raises `ConnectionError` when exceeded.                                                                                          |
| `max_metadata_keys` | 32      | Maximum number of keys allowed in the `metadata` dict passed to `connect()`. Raises `ValueError` if exceeded. Prevents unbounded memory consumption from oversized metadata. |

#### Basic usage

```python
from hyperdjango.channels import InMemoryChannelLayer
from hyperdjango.realtime import ConnectionManager

layer = InMemoryChannelLayer()
mgr = ConnectionManager(layer)

# Register connection
info = await mgr.connect(ws, user_id="user1", metadata={"device": "mobile"})

# Query connections
conn = mgr.get_connection(info.connection_id)
user_conns = mgr.get_user_connections("user1")
all_conns = mgr.get_all_connections()
count = mgr.connection_count

# Send messages
await mgr.send_to_connection(info.connection_id, {"type": "welcome"})
sent = await mgr.send_to_user("user1", {"type": "update"})  # returns count
total = await mgr.broadcast({"type": "announcement"})  # returns count

# Disconnect
await mgr.disconnect(info.connection_id)
```

#### Lifecycle hooks

```python
async def on_connect(info: ConnectionInfo):
    print(f"Connected: {info.user_id}")


async def on_disconnect(info: ConnectionInfo):
    print(f"Disconnected: {info.user_id}")


mgr.on_connect = on_connect
mgr.on_disconnect = on_disconnect
```

#### Methods reference

| Method                                           | Returns                  | Description                                                    |
| ------------------------------------------------ | ------------------------ | -------------------------------------------------------------- |
| `await connect(ws, user_id=None, metadata=None)` | `ConnectionInfo`         | Register connection. Raises `ConnectionError` if max exceeded. |
| `await disconnect(connection_id)`                | `bool`                   | Unregister. Returns True if found.                             |
| `get_connection(connection_id)`                  | `ConnectionInfo \| None` | Get by ID.                                                     |
| `get_user_connections(user_id)`                  | `list[ConnectionInfo]`   | Get all for user.                                              |
| `get_all_connections()`                          | `list[ConnectionInfo]`   | Get all active.                                                |
| `connection_count`                               | `int`                    | Property: number of active connections.                        |
| `await send_to_connection(connection_id, data)`  | `bool`                   | Send to one connection.                                        |
| `await send_to_user(user_id, data)`              | `int`                    | Send to all user connections. Returns count.                   |
| `await broadcast(data)`                          | `int`                    | Send to all connections. Returns count.                        |

---

## WebSocketRateLimiter

Per-connection message limits on the platform's rate limiter
(`hyperdjango.ratelimit`). Each connection has two keys on
`ratelimit.in_process_limiter()` — `messages_per_second` per 1 s and
`messages_per_minute` per 60 s — each the platform's windowed token bucket:

- the **monotonic** clock, so a wall-clock step neither stalls nor refills it;
- the **`RATELIMIT_MAX_BUCKETS`** cap: when a shard is full the least recently
  refilled bucket goes, so connections that were never `reset()` cannot grow
  the table without bound;
- every refusal is counted in
  `hyperdjango_rate_limit_hits_total{backend="memory"}`.

The per-second limit is asked first, so a message it refuses does not use up
the per-minute allowance. A connection lives in one process, so its limit is
in-process whatever `RATE_LIMIT_BACKEND` says.

### WSRateLimitConfig

| Field                 | Type  | Default | Description             |
| --------------------- | ----- | ------- | ----------------------- |
| `messages_per_second` | `int` | 10      | Max messages per second |
| `messages_per_minute` | `int` | 120     | Max messages per minute |

### WebSocketRateLimiter class

```python
class WebSocketRateLimiter:
    def __init__(
        self,
        config: WSRateLimitConfig | None = None,
        limiter: InMemoryRateLimitBackend | None = None,  # default: in_process_limiter()
    )
```

#### Usage

```python
from hyperdjango.channels import error_frame
from hyperdjango.realtime import WebSocketRateLimiter, WSRateLimitConfig

limiter = WebSocketRateLimiter(
    WSRateLimitConfig(messages_per_second=5, messages_per_minute=60)
)

if limiter.check("connection_123"):
    process(message)
else:
    await ws.send_json(error_frame("rate limited"))

# The decision with its numbers (hyperdjango.ratelimit.Admission)
admission = limiter.admission("connection_123")
# admission.allowed, admission.remaining, admission.reset (seconds)

# Reset on disconnect
limiter.reset("connection_123")
```

#### Methods reference

| Method                     | Returns     | Description                                                       |
| -------------------------- | ----------- | ----------------------------------------------------------------- |
| `check(connection_id)`     | `bool`      | Count one message; True if admitted.                              |
| `admission(connection_id)` | `Admission` | Count one message; the binding decision with `remaining`/`reset`. |
| `reset(connection_id)`     | `None`      | Forget the connection's counts.                                   |

`Room` limits its members the same way: `RoomConfig.rate_limit` messages per
minute per member, a key on the same in-process limiter.

---

## Auth Utilities

WebSocket authentication helpers.

> **CSWSH (Cross-Site WebSocket Hijacking) defense.** Both `@ws_authenticated`
> and the `@guard`-based WebSocket path validate the handshake `Origin` before
> authenticating. Same-origin connections are always allowed; a cross-origin
> handshake is refused with close code **4403** unless its Origin is listed in
> the `WS_ALLOWED_ORIGINS` setting (`[]` by default = same-origin only, `"*"` =
> any). Connections with no `Origin` header (native/CLI clients, which don't carry
> a browser's ambient cookies) are allowed.

### ws_authenticated decorator

```python
from hyperdjango.realtime import ws_authenticated


@app.websocket("/ws/chat")
@ws_authenticated
async def chat(ws, user):
    await ws.accept()
    # user is the verified SessionUser
    ...
```

Takes the session token from, in order:

1. Query string: `?token=<value>`
2. The session cookie: `ws.cookies` (the same parser `Request.cookies` uses)
   found by `SessionAuth.session_cookie`, under the `SESSION_COOKIE_NAME`
   setting — renaming the cookie moves HTTP, the upgrade guard and this
   decorator together.

The token is answered by `SessionAuth.session_user` — signature, store
lookup, password hash, authorization stamp, then the identity gate — the
resolution the HTTP middleware and `websocket_upgrade_guard` use. Pass
`session_auth=` to verify with the application's own `SessionAuth`; without it
the platform default (`SessionAuth.from_settings()` over the default store) is
used. Closes the WebSocket with code 4001 when nobody is signed in.

For anything decidable from the handshake prefer
`@app.websocket(pattern, guard=websocket_upgrade_guard(auth, ...))`: it refuses
before the 101 with an HTTP status.

### ws_auth_from_query

```python
from hyperdjango.realtime import ws_auth_from_query

token = ws_auth_from_query(ws)  # str | None
# Extracts ?token=... from query string
```

### The session cookie

There is no separate cookie helper. Read it the way every path does:

```python
token = auth.session_cookie(ws.cookies)  # None when absent or empty
user = await auth.session_user(token)  # SessionUser | None
```

---

## Full Example: Chat Application

```python
from hyperdjango import HyperApp
from hyperdjango.channels import InMemoryChannelLayer, error_frame
from hyperdjango.realtime import (
    Room,
    RoomConfig,
    ConnectionManager,
    WebSocketRateLimiter,
    ws_authenticated,
)

app = HyperApp("chat")
layer = InMemoryChannelLayer()
rooms: dict[str, Room] = {}
connections = ConnectionManager(layer)
limiter = WebSocketRateLimiter()


def get_room(room_id: str) -> Room:
    if room_id not in rooms:
        rooms[room_id] = Room(room_id, layer, RoomConfig(max_members=50))
    return rooms[room_id]


@app.websocket("/ws/chat/{room_id}")
@ws_authenticated
async def chat(ws, user_id, room_id: str):
    await ws.accept()
    conn = await connections.connect(ws, user_id=user_id)
    room = get_room(room_id)
    await room.join(user_id, user_id, ws=ws)
    conn.rooms.add(room_id)

    try:
        async for text in ws.iter_text():
            if not limiter.check(conn.connection_id):
                await ws.send_json(error_frame("rate limited"))
                continue
            await room.send_message(user_id, text)
    finally:
        await room.leave(user_id)
        await connections.disconnect(conn.connection_id)
```

The loop above only handles the **inbound** direction (client → room). To
deliver **outbound** messages (room → this client), subscribe to the room's
channel and pump messages to the socket. Do this with a _cooperative_
bridge — never a blocking thread-queue get — so it works under both the
default and shared event-loop server models (see
[server.md](server.md#concurrency-model-and-how-to-write-handlers-that-scale)):

```python
import asyncio, contextlib


@app.websocket("/ws/chat/{room_id}")
@ws_authenticated
async def chat(ws, user_id, room_id: str):
    await ws.accept()
    room = get_room(room_id)
    await room.join(user_id, user_id, ws=ws)

    # Outbound: channel callbacks fire from other threads, so hop each onto
    # THIS connection's loop with call_soon_threadsafe into an asyncio.Queue.
    loop = asyncio.get_running_loop()
    outgoing: asyncio.Queue = asyncio.Queue(maxsize=1000)

    def on_msg(msg):
        with contextlib.suppress(RuntimeError):  # loop closing/closed
            loop.call_soon_threadsafe(outgoing.put_nowait, msg)

    sub_id = room._channel.subscribe(on_msg)

    async def writer():
        while True:
            msg = await outgoing.get()
            await ws.send_json(msg.data)

    w = asyncio.create_task(writer())
    try:
        async for text in ws.iter_text():  # inbound
            await room.send_message(user_id, text)
    except WebSocketDisconnect:
        pass
    finally:
        w.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await w
        room._channel.unsubscribe(sub_id)
        await room.leave(user_id)
```

!!! warning "Do not park a thread per connection"
A blocking bridge like `await loop.run_in_executor(None, thread_queue.get)`
dedicates one OS thread to each connection. Under the **default** shared
event-loop model that exhausts the loop's executor and stalls delivery.
Always use the `asyncio.Queue` + `call_soon_threadsafe` pattern above (or
the framework's `websocket_channel_handler` / `Room`, which already do).
The `services/websocket_chat` app is the full, working reference. If a
handler genuinely must do heavy synchronous per-message work, opt that
deployment out with `WEBSOCKET_CONCURRENCY=thread` — see
[server.md](server.md#concurrency-model-and-how-to-write-handlers-that-scale).

---

## Thread Safety

All real-time components are thread-safe for Python 3.15t free-threading:

- **Room**: All member, typing indicator and history operations acquire a `threading.Lock`. Message sending uses lock-protected member lookup to prevent TOCTOU races (e.g., a member leaving between permission check and message dispatch).
- **ConnectionManager**: Connection registration, user mapping, and lifecycle hooks are all lock-protected.
- **WebSocketRateLimiter**: keys on `InMemoryRateLimitBackend`, whose buckets are sharded by key, each shard under its own lock.

---

## See Also

- [channels.md](channels.md) -- Lower-level Channel, ChannelGroup, ChannelLayer (the foundation for all real-time patterns)
- [tasks.md](tasks.md) -- Background task queue (for deferred work triggered by real-time events)
- [i18n.md](i18n.md) -- Internationalization (for localized notification content)
