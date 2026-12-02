"""
Example: WebSocket Chat with HyperDjango.

Demonstrates:
- HyperApp with native Zig HTTP server + RFC 6455 WebSocket (SIMD XOR unmasking)
- Channel pub/sub (InMemoryChannelLayer) with presence tracking and message history
- Room system with member roles, rate limiting, typing indicators
- ConnectionManager for WebSocket lifecycle management
- WebSocketRateLimiter: per-second and per-minute limits on the platform limiter
- The platform's accounts on HTTP and WebSocket alike: ``hyper_users`` rows,
  the default ``SessionAuth`` with a ``TokenEngine``, register / login /
  logout / password through ``mount_account_routes`` rendering this service's
  pages, and every socket admitted before the 101 by
  ``websocket_upgrade_guard`` reading the same session
- RBAC: removing a message is a moderator action for the ``staff`` role
  (``@guard(Require.staff())``)
- CSRF protection (double-submit cookie pattern) on every state-changing request
- SecurityHeaders middleware (X-Frame-Options, CSP, HSTS)
- htmx for interactive room management (no page reloads)
- Page context from the platform's context processors
  (``app.render(..., request=request)``)
- Model definitions with validation, database persistence
- Template rendering with the Zig template engine
- Self-managing setup via `hyper setup`
- Channel and LiveQuery delivery through the platform's ``ChannelBridge``
  pumped by ``ws_pump`` — no thread parked per connection, a bounded queue
  per socket, typed client frames dispatched to handlers, and every
  subscription released when the socket closes. See docs/channels.md.

The service declares no user table, no password column and no account
handler; a room's creator and a message's author are foreign keys to
``hyper_users``.

Run:
    uv run hyper service run websocket_chat
"""

import threading
from pathlib import Path
from urllib.parse import parse_qs

from hyperdjango import BaseModel as ValidatedModel
from hyperdjango import HTTPException, HyperApp, Response
from hyperdjango.admin import HyperAdmin
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.signin import (
    AccountTemplates,
    RegisterBody,
    mount_account_routes,
)
from hyperdjango.auth.user import User
from hyperdjango.body import read_body
from hyperdjango.channels import (
    ChannelBridge,
    InMemoryChannelLayer,
    error_frame,
    frame_time,
    set_channel_layer,
    ws_frame,
    ws_pump,
)
from hyperdjango.conf import DEFAULTS, get_setting
from hyperdjango.counters import CounterCache
from hyperdjango.db.pgzig_connection import IntegrityError
from hyperdjango.digits import ascii_digits
from hyperdjango.guard import (
    Require,
    guard,
    websocket_upgrade_guard,
)
from hyperdjango.htmx import is_htmx, vary_on_htmx
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, row_id_ceiling
from hyperdjango.openapi import mount_docs
from hyperdjango.realtime import (
    ConnectionManager,
    LiveQuery,
    LiveSubscriptionLimitError,
    Room,
    RoomConfig,
    RoomMessage,
    WebSocketRateLimiter,
    WSRateLimitConfig,
)
from hyperdjango.services_runner import app_database_url
from hyperdjango.signals import post_delete, post_save
from hyperdjango.types import JSONValue
from hyperdjango.validation.core.fields import Field as VField
from hyperdjango.validation.core.validator import ValidationError, ValidationErrors
from hyperdjango.web_stack import WebProfile, use_web_stack

_APP_DIR = Path(__file__).parent

# Set per-app defaults (DEFAULTS tier — env vars still override)
DEFAULTS["DATABASE_URL"] = app_database_url("websocket_chat")

DATABASE_URL = get_setting("DATABASE_URL")

MAX_MESSAGE_LENGTH = 4000


# --- Models: the account is the platform's User; rooms and messages point at it ---


class ChatRoom(TimestampMixin, Model):
    class Meta:
        table = "chat_rooms"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(unique=True)
    description: str = Field(default="")
    created_by: int = Field(foreign_key=User, on_delete="CASCADE", index=True)
    # Kept by the database: ChatMessage's Meta.counters trigger moves it in the
    # statement that inserts or deletes a message, whoever writes it.
    message_count: int = Field(default=0)


class ChatMessage(TimestampMixin, Model):
    class Meta:
        table = "chat_messages"
        counters = (CounterCache(ChatRoom, "message_count", fk="room_id"),)

    id: int = Field(primary_key=True, auto=True)
    room_id: int = Field(foreign_key=ChatRoom, on_delete="CASCADE", index=True)
    user_id: int = Field(foreign_key=User, on_delete="CASCADE", index=True)
    # The name the author posted under, as the room saw it at the time.
    username: str = Field()
    content: str = Field()


# --- App setup ---

app = HyperApp(
    title="WebSocket Chat",
    database=DATABASE_URL,
    templates=str(_APP_DIR / "templates"),
    static=str(_APP_DIR / "static"),
    debug=get_setting("DEBUG"),
)

# Middleware — order matters: outermost first
# No CSRF exemptions: the WebSocket upgrades and the JSON reads are GETs,
# which CSRF never checks, and every write — the moderator's DELETE included —
# must carry the token.
auth = SessionAuth.from_settings()
use_web_stack(app, WebProfile.BROWSER, session=auth)


# HyperAdmin
admin = HyperAdmin(
    app,
    prefix="/admin",
    title="Chat Admin",
)

# Channel layer + real-time infrastructure
layer = InMemoryChannelLayer()
set_channel_layer(layer)

rate_limiter = WebSocketRateLimiter(
    WSRateLimitConfig(
        messages_per_second=5,
        messages_per_minute=60,
    )
)

conn_manager = ConnectionManager(layer)

# Room cache — lazily populated on first WebSocket connect per room
_rooms: dict[int, Room] = {}
_rooms_lock = threading.Lock()
_room_config = RoomConfig(
    max_members=100,
    history_size=100,
    rate_limit=30,
    require_auth=True,
)


def _get_room(room_id: int) -> Room:
    """Get or create a Room instance for the given room ID."""
    with _rooms_lock:
        if room_id not in _rooms:
            _rooms[room_id] = Room(str(room_id), layer, _room_config)
        return _rooms[room_id]


# --- LiveQuery: model change subscriptions over WebSocket ---
live = LiveQuery(layer)

#: The models whose changes this app announces, and the only ones /ws/live
#: subscribes to.
_LIVE_MODELS: frozenset[str] = frozenset({"ChatMessage", "ChatRoom"})


@post_save.connect(dispatch_uid="livequery_post_save")
async def _livequery_on_save(sender, instance=None, created=False, **kwargs):
    """Bridge post_save signals into LiveQuery notifications."""
    if instance is None:
        return
    model_name = type(instance).__name__
    if model_name not in _LIVE_MODELS:
        return
    data = instance.to_dict()
    if created:
        await live.notify_create(model_name, instance.id, data)
    else:
        await live.notify_update(model_name, instance.id, data, list(data.keys()))


@post_delete.connect(dispatch_uid="livequery_post_delete")
async def _livequery_on_delete(sender, instance=None, **kwargs):
    """Bridge post_delete signals into LiveQuery notifications."""
    if instance is None:
        return
    model_name = type(instance).__name__
    if model_name in _LIVE_MODELS:
        # The row's last fields ride along so a filtered subscriber (say
        # room_id:5) hears the delete of a row it was shown, and only that.
        await live.notify_delete(model_name, instance.id, instance.to_dict())


def _parse_live_filter(spec: str) -> dict[str, object]:
    """Parse a filter query param spec into a dict.

    Format: "field1:value1,field2:value2" with optional type suffix:
      room_id:5      → {"room_id": 5}   (int auto-detected)
      status:active  → {"status": "active"}
      is_pinned:true → {"is_pinned": True}  (bool auto-detected)
    """
    filters: dict[str, object] = {}
    for pair in spec.split(","):
        pair = pair.strip()
        if not pair or ":" not in pair:
            continue
        key, _, raw = pair.partition(":")
        key = key.strip()
        raw = raw.strip()
        if not key:
            continue
        # Auto-detect scalar type
        if raw.lower() == "true":
            filters[key] = True
        elif raw.lower() == "false":
            filters[key] = False
        elif raw.lower() in ("null", "none"):
            filters[key] = None
        elif ascii_digits(raw.lstrip("-")):
            filters[key] = int(raw)
        else:
            filters[key] = raw
    return filters


@app.websocket(
    "/ws/live",
    guard=websocket_upgrade_guard(auth, Require.authenticated()),
)
async def live_query_ws(ws):
    """LiveQuery WebSocket — subscribe to filtered model change events.

    Connect:
      ws://host/ws/live?models=ChatMessage
      ws://host/ws/live?models=ChatMessage&filter_ChatMessage=room_id:5
      ws://host/ws/live?models=ChatMessage,ChatRoom&filter_ChatMessage=room_id:5

    Receives: {"type":"model_change","model_name":"ChatMessage","action":"create",...}

    Demonstrates LiveQuery with filters — each change is delivered only to the
    subscriptions whose filter key/value pairs it matches, found through the
    LiveQuery's index rather than by testing every subscriber. A request for
    more subscriptions than LIVEQUERY_MAX_SUBSCRIPTIONS_PER_CONNECTION (or a
    filter value that is not a JSON scalar) is answered with
    {"type":"error","detail":...} and a 1008 close.

    The changes carry message contents, so the socket is admitted only for a
    signed-in session, decided before the handshake like /ws/chat.
    """
    params = parse_qs(ws.query_string)
    models_param = params.get("models", ["ChatMessage"])
    model_names = [m.strip() for m in models_param[0].split(",") if m.strip()]

    # Parse per-model filter specs: filter_ModelName=field:value,field:value
    filters_by_model: dict[str, dict[str, object]] = {}
    for model_name in model_names:
        filter_param = params.get(f"filter_{model_name}")
        if filter_param and filter_param[0]:
            filters_by_model[model_name] = _parse_live_filter(filter_param[0])

    # Only the models this app announces. A model name is a channel in the
    # layer (and a LISTEN under PgChannelLayer) that lives for the process, so
    # a name the client made up must not create one.
    unknown = [m for m in model_names if m not in _LIVE_MODELS]
    if unknown:
        await ws.send_json(error_frame(f"unknown live model(s): {unknown}"))
        await ws.close(1008, "unknown model")
        return

    # LiveQuery calls its subscribers on the publishing thread; the platform
    # bridge carries each change onto this socket's loop (no thread parked per
    # connection) and ws_pump writes it out while answering pings. One
    # LiveConnection per socket: every exit from this block — the client
    # disconnecting, the socket closing, a send failing, this handler raising —
    # unwatches everything the socket subscribed to.
    async with ChannelBridge(max_queue=500) as bridge:
        with live.connection() as conn:
            try:
                for model_name in model_names:
                    conn.watch(
                        model_name,
                        bridge.deliver,
                        filters=filters_by_model.get(model_name),
                    )
            except (LiveSubscriptionLimitError, TypeError, ValueError) as err:
                await ws.send_json(error_frame(str(err)))
                await ws.close(1008, "subscription refused")
                return

            await ws.send_json(
                ws_frame("subscribed", models=model_names, filters=filters_by_model)
            )
            await ws_pump(ws, bridge)


@app.get("/api/live/status")
async def live_status(request):
    """LiveQuery subscription status (for debugging/monitoring)."""
    return Response.json(
        {
            "active_subscriptions": live.subscription_count(),
            "watched_models": live.watched_models(),
        }
    )


# --- Validation schemas ---


class Registration(RegisterBody):
    """The platform's registration body, with this service's length for a
    username. The password's only rule is the configured policy."""

    username: str = VField(min_length=1, max_length=30, strip_whitespace=True)


class CreateRoomSchema(ValidatedModel):
    name: str = VField(min_length=1, max_length=100, strip_whitespace=True)
    description: str = VField(default="", max_length=200, strip_whitespace=True)


async def _get_room_history(room_id, limit=50):
    """Fetch and format message history for a room."""
    messages = (
        await ChatMessage.objects.filter(room_id=room_id)
        .order_by("-id")
        .limit(limit)
        .all()
    )
    return [
        {
            "id": m.id,
            "username": m.username,
            "content": m.content,
            "timestamp": frame_time(m.created_at),
        }
        for m in reversed(messages)
    ]


# --- Startup hook ---


# --- Account routes: the platform's, rendering this service's pages ---

mount_account_routes(
    app,
    auth=auth,
    templates=AccountTemplates(login="login.html", register="register.html"),
    prefix="",
    register_body=Registration,
)


# --- Room routes ---


@app.get("/")
@guard(Require.authenticated(redirect_url="/login"))
async def room_list(request):
    rooms = await ChatRoom.objects.order_by("id").all()
    return app.render(
        "index.html",
        {"rooms": rooms, "room_count": len(rooms)},
        request=request,
    )


@app.post("/rooms/create")
@guard(Require.authenticated(redirect_url="/login"))
@vary_on_htmx
async def create_room(request):
    """Create a new room. Returns HTML partial for htmx or redirects."""
    try:
        data = await read_body(request, CreateRoomSchema)
    except (ValidationError, ValidationErrors) as exc:
        if is_htmx(request):
            return app.render("_partials/form_error.html", {"message": str(exc)})
        return Response.redirect("/")

    room = ChatRoom(
        name=data.name,
        description=data.description,
        created_by=request.user.id,
    )
    try:
        await room.save()
    except IntegrityError:
        if is_htmx(request):
            return app.render(
                "_partials/form_error.html", {"message": "Room already exists"}
            )
        return Response.redirect("/")

    # htmx request — the new room's row, from the same partial the list
    # renders, for in-place insertion.
    if is_htmx(request):
        return app.render("_partials/room_row.html", {"room": room})

    return Response.redirect("/")


@app.get("/rooms/{room_id:int}")
@guard(Require.authenticated(redirect_url="/login"))
async def room_page(request, room_id):
    room = await ChatRoom.objects.filter(id=room_id).first()
    if not room:
        raise HTTPException(404, "Room not found")

    return app.render(
        "room.html",
        {"room_id": room.id, "room_name": room.name},
        request=request,
    )


# --- API routes ---


@app.get("/api/rooms/")
async def api_list_rooms(request):
    """List all rooms with their message counts (JSON API) — one query: the
    count is the room's own column, kept by the ChatMessage counter trigger."""
    rooms = await ChatRoom.objects.order_by("id").all()
    return Response.json(
        [
            {
                "id": r.id,
                "name": r.name,
                "description": r.description,
                "message_count": r.message_count,
                "created_at": str(r.created_at),
            }
            for r in rooms
        ]
    )


@app.get("/api/rooms/{room_id:int}/history")
@guard(Require.authenticated())
async def room_history(request, room_id):
    """Fetch message history for a room (JSON API) — for signed-in members,
    like the room page and its socket."""
    history = await _get_room_history(room_id)
    return Response.json(history)


@app.delete("/api/messages/{message_id:int}")
@guard(Require.staff())
async def remove_message(request, message_id: int):
    """Remove a message — a moderator action, so the RBAC ``staff`` role.

    Deleted through the instance, so ``post_delete`` fires and LiveQuery
    subscribers watching the room hear the removal.
    """
    message = await ChatMessage.objects.filter(id=message_id).first()
    if message is None:
        raise HTTPException(404, "Message not found")
    await message.delete()
    return Response.json({"id": message_id, "removed": True})


@app.get("/api/rooms/{room_id:int}/search")
@guard(Require.authenticated(redirect_url="/login"))
async def room_search(request, room_id):
    """Search messages within a room by keyword."""
    q = request.query("q", "").strip()
    if not q or len(q) < 2:
        raise HTTPException(400, "Search query must be at least 2 characters")

    messages = await (
        ChatMessage.objects.filter(room_id=room_id, content__icontains=q)
        .order_by("-id")
        .limit(50)
        .all()
    )
    return Response.json(
        [
            {
                "id": m.id,
                "username": m.username,
                "content": m.content,
                "timestamp": frame_time(m.created_at),
            }
            for m in messages
        ]
    )


app.mount_health()
mount_docs(app)


# --- WebSocket handler ---


@app.channel(
    "/ws/room/{room}",
    guard=websocket_upgrade_guard(auth, Require.authenticated()),
)
async def room_broadcast(text, channel, ws):
    """Room-per-URL broadcast, with no per-room wiring at all.

    ``/ws/room/alpha`` and ``/ws/room/beta`` are distinct channels because the
    channel name is derived from the pattern with the captured value filled in
    (``ws:room:alpha``), so a message published on one is never delivered to a
    client on the other. Contrast ``/ws/chat/{room_id}`` below, whose room is a stored row
    (found by its guard before the handshake) with presence, history and
    persistence.

    The ``guard=`` runs BEFORE the handshake, so an unauthenticated client gets
    a 401 rather than a completed upgrade followed by a close frame.
    """
    await channel.publish({"room": ws.path_params["room"], "text": text})


async def _chat_room(request, ctx, room_id: str) -> ChatRoom | None:
    """The room a chat socket asked for, or None (the 404 before the 101): an
    id past the room table's key names no room and is not asked of the
    database."""
    rid = int(room_id)
    if not 0 < rid <= row_id_ceiling(ChatRoom):
        return None
    return await ChatRoom.objects.filter(id=rid).first()


@app.websocket(
    "/ws/chat/{room_id:int}",
    guard=websocket_upgrade_guard(
        auth,
        Require.authenticated(),
        Require.resource(
            "room",
            resolver=_chat_room,
            from_path="room_id",
            deny_message="Room not found",
        ),
    ),
)
async def chat_ws(ws):
    """Main chat WebSocket handler.

    Demonstrates: pre-upgrade session auth, Channel pub/sub with presence,
    Room system with typing indicators, rate limiting, message persistence,
    and bidirectional async message loop.

    ``websocket_upgrade_guard`` decides admission before the 101 — an
    anonymous client gets a plain 401 that proxies and limiters see — from the
    same platform session HTTP requests resolve, and hands the user it
    admitted to this handler as ``ws.user``: the session is resolved once per
    connection.
    """
    await ws.accept()
    user = ws.user
    user_id = str(user.id)
    username = user.username
    # The room is the path's, parsed by the router and found by the guard
    # before the handshake: a bad or missing room was an HTTP 404, never an
    # accepted socket closed after the fact.
    room_id = ws.path_params["room_id"]

    # Get Room instance (lazy creation with channel layer)
    room = _get_room(room_id)

    # Register with ConnectionManager for lifecycle tracking
    conn_info = await conn_manager.connect(ws, user_id=user_id)
    connection_id = conn_info.connection_id

    # Join room — triggers presence broadcast to existing members
    await room.join(user_id, username, ws=ws)

    # Send message history from database
    history = await _get_room_history(room_id)
    await ws.send_json(ws_frame("history", messages=history))

    # Send current presence list
    members = room.get_members()
    await ws.send_json(
        ws_frame(
            "presence",
            members=[
                {"user_id": m.user_id, "display_name": m.display_name} for m in members
            ],
        )
    )

    async def on_message(frame: dict[str, JSONValue]) -> None:
        """A chat line: rate-limited, persisted, then broadcast to the room."""
        if not rate_limiter.check(connection_id):
            await ws.send_json(
                ws_frame("rate_limited", detail="Too many messages — slow down")
            )
            return
        raw = frame.get("content", "")
        if not isinstance(raw, str):
            await ws.send_json(error_frame("content must be text"))
            return
        content = raw.strip()
        if not content:
            return
        if len(content) > MAX_MESSAGE_LENGTH:
            await ws.send_json(
                error_frame(f"Message too long (max {MAX_MESSAGE_LENGTH})")
            )
            return

        async def persist(_: RoomMessage) -> None:
            await ChatMessage(
                room_id=room_id,
                user_id=int(user_id),
                username=username,
                content=content,
            ).save()

        # The room admits the line (membership, its rate limit) before it is
        # stored, and stores it before it is published: a refused message is
        # neither saved nor seen.
        try:
            await room.send_message(user_id, content, persist=persist)
        except PermissionError:
            await ws.send_json(
                ws_frame("rate_limited", detail="Room rate limit exceeded")
            )
        except ValueError as ve:
            await ws.send_json(error_frame(str(ve)))

    async def on_typing(frame: dict[str, JSONValue]) -> None:
        await room.set_typing(user_id, frame.get("typing") is True)

    # The room's channel reaches this socket through the platform bridge:
    # channel callbacks fire on whichever thread published (another member's
    # socket loop, a worker thread), the bridge carries each message onto this
    # socket's loop without parking a thread per connection, and ws_pump runs
    # the reader and writer together until either side ends.
    try:
        async with ChannelBridge(max_queue=1000) as bridge:
            bridge.subscribe(room.channel)
            await ws_pump(
                ws, bridge, handlers={"message": on_message, "typing": on_typing}
            )
    finally:
        await room.leave(user_id)
        rate_limiter.reset(connection_id)
        await conn_manager.disconnect(connection_id)


# ---------------------------------------------------------------------------
# HyperAdmin model registration
# ---------------------------------------------------------------------------

# Accounts, roles and permissions: the platform's self-managing user admin
# (password changes through change_password, grants through the checker).
admin.register_auth_models()

admin.register(
    ChatRoom,
    list_display=["id", "name", "created_by", "created_at"],
    search_fields=["name"],
)

admin.register(
    ChatMessage,
    list_display=["id", "room_id", "username", "content", "created_at"],
    search_fields=["username", "content"],
    list_filter=["room_id"],
    ordering="-created_at",
)


if __name__ == "__main__":
    app.run()
