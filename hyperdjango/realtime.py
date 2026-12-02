"""
High-level real-time patterns built on channels.py and websocket.py.

Provides production-ready abstractions for common real-time use cases:

1. **Room** -- Chat/collaboration rooms with member management, roles, moderation
2. **LiveQuery** -- Model change subscriptions (create/update/delete push)
3. **ConnectionManager** -- WebSocket connection lifecycle management
4. **WebSocketRateLimiter** -- Per-connection message limits on the platform's
   in-process rate limiter
5. **Auth utilities** -- WebSocket authentication helpers

User notifications — an inbox, per-kind delivery preferences, realtime push
and email — are :mod:`hyperdjango.notifications`.

All patterns are built on top of Channel/ChannelLayer from channels.py
and WebSocket from websocket.py. Thread-safe for Python 3.14t.

Usage:
    from hyperdjango.realtime import (
        Room, RoomConfig, RoomMember, RoomMessage,
        LiveQuery, ModelChange,
        ConnectionManager, ConnectionInfo,
        WebSocketRateLimiter, WSRateLimitConfig,
        ws_authenticated, ws_auth_from_query,
    )

    # Chat room
    layer = InMemoryChannelLayer()
    room = Room("general", layer)
    member = await room.join("user1", "Alice")
    msg = await room.send_message("user1", "Hello!")

    # Live queries
    live = LiveQuery(layer)
    sub_id = live.watch("Post")
    await live.notify_create("Post", 1, {"title": "New post"})

    # Connection management
    mgr = ConnectionManager(layer)
    info = await mgr.connect(ws, user_id="user1")
    await mgr.send_to_user("user1", {"type": "ping"})
"""

import asyncio
import functools
import inspect
import threading
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import datetime

from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.channels import (
    Channel,
    ChannelLayer,
    Message,
    frame_time,
    ws_frame,
)
from hyperdjango.clock import unix_time, utc_now
from hyperdjango.conf import get_setting
from hyperdjango.database import Database, defer_effect
from hyperdjango.extensions import require_sync_callable
from hyperdjango.immortal import object_setattr, pin_class
from hyperdjango.keybuilder import injective_join
from hyperdjango.logging import logger
from hyperdjango.native import fast_json_dumps
from hyperdjango.ratelimit import (
    Admission,
    InMemoryRateLimitBackend,
    admit_in_process,
    in_process_limiter,
)
from hyperdjango.signing import SESSION_SECRETS, deployment_secrets
from hyperdjango.types import JSONValue
from hyperdjango.websocket import WebSocket, is_ws_origin_allowed

# ---------------------------------------------------------------------------
# Room
# ---------------------------------------------------------------------------

__all__ = [
    "RoomMember",
    "RoomConfig",
    "RoomMessage",
    "Room",
    "ModelChange",
    "LiveQuery",
    "LiveConnection",
    "LiveFilterValue",
    "LiveSubscriptionLimitError",
    "LiveConnectionClosedError",
    "LIVEQUERY_LIMIT_SETTING",
    "ConnectionInfo",
    "ConnectionManager",
    "WSRateLimitConfig",
    "WebSocketRateLimiter",
    "ws_authenticated",
    "ws_auth_from_query",
]


@dataclass(slots=True)
class RoomMember:
    """A member of a Room with role and connection state."""

    user_id: str
    display_name: str
    role: str  # "member", "moderator", "admin"
    joined_at: datetime
    ws: WebSocket | None = None  # None if joined but not connected


@dataclass(slots=True)
class RoomConfig:
    """Configuration for a Room."""

    max_members: int = 100
    history_size: int = 100
    require_auth: bool = True
    allowed_message_types: frozenset[str] = frozenset(
        {"text", "image", "file", "system"}
    )
    rate_limit: int = 30  # messages per minute per user
    max_message_length: int = 65536  # 64 KB max message content


@dataclass(slots=True)
class RoomMessage:
    """A message sent in a Room."""

    id: str
    room_id: str
    user_id: str
    display_name: str
    content: str
    message_type: str
    timestamp: datetime
    edited: bool = False
    deleted: bool = False

    def to_frame(self) -> dict[str, JSONValue]:
        """The ``message`` frame a room publishes (:func:`ws_frame`), its
        timestamp ISO 8601."""
        return ws_frame(
            "message",
            id=self.id,
            room_id=self.room_id,
            user_id=self.user_id,
            display_name=self.display_name,
            content=self.content,
            message_type=self.message_type,
            timestamp=frame_time(self.timestamp),
            edited=self.edited,
            deleted=self.deleted,
        )


class Room:
    """High-level chat room with member management, roles, moderation.

    Built on Channel + ChannelGroup for pub/sub and presence.

    Usage:
        layer = InMemoryChannelLayer()
        room = Room("general", layer)

        member = await room.join("user1", "Alice")
        msg = await room.send_message("user1", "Hello everyone!")

        await room.kick("user2", reason="spam")
        await room.ban("user3", reason="harassment")

        members = room.get_members()
        history = room.get_history(limit=20)
    """

    def __init__(
        self,
        room_id: str,
        layer: ChannelLayer,
        config: RoomConfig | None = None,
    ):
        self.room_id: str = room_id
        self.layer: ChannelLayer = layer
        self.config: RoomConfig = config or RoomConfig()
        self._channel: Channel = layer.channel(
            f"room:{room_id}", max_history=self.config.history_size
        )
        self._members: dict[str, RoomMember] = {}
        self._banned: set[str] = set()
        self._history: deque[RoomMessage] = deque(maxlen=self.config.history_size)
        self._typing: dict[str, float] = {}  # user_id -> timestamp
        # Per-member message limit on the platform's in-process limiter, under
        # this room's own key space (two Room objects may share a room_id).
        self._limiter: InMemoryRateLimitBackend = in_process_limiter()
        self._limit_namespace: str = uuid.uuid4().hex
        self._lock: threading.Lock = threading.Lock()
        self._typing_timeout: float = 5.0  # seconds before typing expires

    @property
    def channel(self) -> Channel:
        """The channel the room's messages, presence and typing go out on.

        Subscribe a member's socket to it through a ``ChannelBridge``.
        """
        return self._channel

    async def join(
        self,
        user_id: str,
        display_name: str,
        ws: WebSocket | None = None,
        role: str = "member",
    ) -> RoomMember:
        """Add a member to the room.

        Args:
            user_id: Unique user identifier.
            display_name: Display name shown in room.
            ws: Optional WebSocket connection.
            role: Member role -- "member", "moderator", or "admin".

        Returns:
            RoomMember instance.

        Raises:
            PermissionError: If user is banned or room is full.
        """
        with self._lock:
            if user_id in self._banned:
                raise PermissionError(
                    f"User '{user_id}' is banned from room '{self.room_id}'"
                )
            if (
                len(self._members) >= self.config.max_members
                and user_id not in self._members
            ):
                raise PermissionError(
                    f"Room '{self.room_id}' is full ({self.config.max_members} members)"
                )
            member = RoomMember(
                user_id=user_id,
                display_name=display_name,
                role=role,
                joined_at=utc_now(),
                ws=ws,
            )
            self._members[user_id] = member

        self._channel.join(user_id, metadata={"name": display_name, "role": role})

        await self.broadcast(
            ws_frame(
                "member_joined",
                user_id=user_id,
                display_name=display_name,
                role=role,
            )
        )

        return member

    async def leave(self, user_id: str) -> bool:
        """Remove a member from the room.

        Returns:
            True if the member was present and removed.
        """
        with self._lock:
            removed = self._members.pop(user_id, None)
            self._typing.pop(user_id, None)
        self._limiter.reset(self._limit_key(user_id))
        if removed is None:
            return False

        self._channel.leave(user_id)

        await self.broadcast(
            ws_frame(
                "member_left",
                user_id=user_id,
                display_name=removed.display_name,
            )
        )

        return True

    def _limit_key(self, user_id: str) -> str:
        return injective_join([self._limit_namespace, user_id])

    def _check_rate_limit(self, user_id: str) -> bool:
        """Count one message from ``user_id`` against ``config.rate_limit``
        per minute; True if it is admitted. The platform limiter decides
        (monotonic clock, bucket cap, refusals counted)."""
        return admit_in_process(
            self._limiter, self._limit_key(user_id), self.config.rate_limit, 60
        ).allowed

    async def send_message(
        self,
        user_id: str,
        content: str,
        message_type: str = "text",
        *,
        persist: Callable[[RoomMessage], Awaitable[None]] | None = None,
    ) -> RoomMessage:
        """Send a message to the room.

        Every admission check runs first — the type, the length, membership,
        the room's rate limit — then ``persist`` (when given) stores the
        message, and only then is it added to the history and published. A
        message the room refuses is never stored, and one whose store raised
        is never published: the stored record and what members saw are the
        same set of messages.

        Args:
            user_id: Sender's user ID (must be a member).
            content: Message content.
            message_type: Type of message ("text", "image", "file", "system").
            persist: Stores the admitted message (the application's model row);
                its exception propagates and nothing is published.

        Returns:
            RoomMessage instance.

        Raises:
            PermissionError: If user is not a member, banned, or rate limited.
            ValueError: If message_type is not allowed.
        """
        if message_type not in self.config.allowed_message_types:
            raise ValueError(
                f"Message type '{message_type}' not allowed. "
                f"Allowed: {self.config.allowed_message_types}"
            )

        if len(content) > self.config.max_message_length:
            raise ValueError(
                f"Message content too long ({len(content)} bytes, "
                f"max {self.config.max_message_length})"
            )

        # Hold lock for the full check-and-get to prevent TOCTOU race
        # where member could leave between the check and reading display_name.
        with self._lock:
            member = self._members.get(user_id)
            if member is None:
                raise PermissionError(
                    f"User '{user_id}' is not a member of room '{self.room_id}'"
                )
            display_name = member.display_name

        if not self._check_rate_limit(user_id):
            raise PermissionError(
                f"Rate limit exceeded ({self.config.rate_limit} messages/minute)"
            )

        msg = RoomMessage(
            id=uuid.uuid4().hex,
            room_id=self.room_id,
            user_id=user_id,
            display_name=display_name,
            content=content,
            message_type=message_type,
            timestamp=utc_now(),
        )

        if persist is not None:
            await persist(msg)

        with self._lock:
            self._history.append(msg)

        await self._channel.publish(
            msg.to_frame(),
            sender=user_id,
        )

        return msg

    async def broadcast(self, data: dict[str, object]) -> None:
        """Broadcast a system message to all room members."""
        await self._channel.publish(data, sender="system")

    def get_members(self) -> list[RoomMember]:
        """Get list of all current room members."""
        with self._lock:
            return list(self._members.values())

    def get_member(self, user_id: str) -> RoomMember | None:
        """Get a specific member by user ID."""
        with self._lock:
            return self._members.get(user_id)

    def get_history(self, limit: int = 50) -> list[RoomMessage]:
        """Get recent message history.

        Args:
            limit: Maximum number of messages to return.

        Returns:
            List of RoomMessage, most recent last.
        """
        with self._lock:
            items = list(self._history)
        return items[-limit:]

    # -- Moderation --

    async def kick(self, user_id: str, reason: str = "") -> bool:
        """Kick a user from the room (they can rejoin).

        Returns:
            True if the user was a member and was kicked.
        """
        # leave() already checks membership atomically under lock.
        # No separate membership check needed -- avoids TOCTOU race
        # and avoids holding lock across the await in leave().
        removed = await self.leave(user_id)
        if removed:
            await self.broadcast(
                ws_frame(
                    "member_kicked",
                    user_id=user_id,
                    reason=reason,
                )
            )
        return removed

    async def ban(self, user_id: str, reason: str = "") -> bool:
        """Ban a user from the room (they cannot rejoin).

        Returns:
            True if the ban was applied (user was not already banned).
        """
        with self._lock:
            if user_id in self._banned:
                return False
            self._banned.add(user_id)
            was_member = user_id in self._members

        if was_member:
            await self.leave(user_id)

        await self.broadcast(
            ws_frame(
                "member_banned",
                user_id=user_id,
                reason=reason,
            )
        )

        return True

    async def unban(self, user_id: str) -> bool:
        """Remove a ban on a user.

        Returns:
            True if the user was banned and is now unbanned.
        """
        with self._lock:
            if user_id not in self._banned:
                return False
            self._banned.discard(user_id)
        return True

    def is_banned(self, user_id: str) -> bool:
        """Check if a user is banned from the room."""
        with self._lock:
            return user_id in self._banned

    # -- Typing indicators --

    async def set_typing(self, user_id: str, typing: bool = True) -> None:
        """Set typing indicator for a user.

        Args:
            user_id: The user who is typing.
            typing: True if typing, False to clear.
        """
        with self._lock:
            if typing:
                self._typing[user_id] = unix_time()
            else:
                self._typing.pop(user_id, None)

        await self.broadcast(
            ws_frame(
                "typing",
                user_id=user_id,
                typing=typing,
            )
        )

    def get_typing_users(self) -> list[str]:
        """Get list of user IDs currently typing.

        Automatically expires typing indicators older than the timeout.
        """
        now = unix_time()
        cutoff = now - self._typing_timeout
        with self._lock:
            expired = [uid for uid, ts in self._typing.items() if ts < cutoff]
            for uid in expired:
                del self._typing[uid]
            return list(self._typing.keys())


# ---------------------------------------------------------------------------
# LiveQuery
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ModelChange:
    """Describes a model change event."""

    model_name: str
    action: str  # "create", "update", "delete"
    pk: int | str
    #: When it changed (aware, UTC); ISO 8601 in its frame. Required: a
    #: default factory is a closure cell every constructing thread reads.
    timestamp: datetime
    data: dict[str, object] | None = None  # serialized fields (create/update)
    changed_fields: list[str] | None = None  # only for update


#: A live-query filter value. Matching is equality between the value and the
#: change's field of the same name, and subscriptions are indexed by
#: ``(field, value)``, so a value must be a hashable JSON scalar.
type LiveFilterValue = str | int | float | bool | None

_LIVE_FILTER_VALUE_TYPES: tuple[type, ...] = (str, int, float, bool, type(None))

#: The setting that bounds one connection's subscriptions.
LIVEQUERY_LIMIT_SETTING = "LIVEQUERY_MAX_SUBSCRIPTIONS_PER_CONNECTION"

#: Model channels one LiveQuery keeps resolved for its publishers. Model names
#: are the application's, a few dozen to a few hundred; a name past this is
#: still published, through ``ChannelLayer.channel()``, just not remembered —
#: so a caller passing names it did not choose cannot grow the map.
_MODEL_CHANNEL_CACHE_MAX = 4096


class LiveSubscriptionLimitError(RuntimeError):
    """A live connection asked for more subscriptions than it is allowed.

    The message names ``LIVEQUERY_MAX_SUBSCRIPTIONS_PER_CONNECTION`` and its
    value: every subscription is work on every matching publish, and a client
    choosing how many it holds is a client choosing that work.
    """


class LiveConnectionClosedError(RuntimeError):
    """A subscription was asked of a live connection that has been closed."""


@dataclass(frozen=True, slots=True, init=False)
class _LiveSubscription:
    """One subscriber on one model, immutable once registered.

    ``filters`` is the whole filter as sorted ``(field, value)`` pairs. The
    first pair is the one the subscription is indexed under (``index_pair``);
    ``rest`` is what is still compared once the index has found it.

    One is built per watch, on the thread serving the connection; the
    constructor is written because a generated frozen one reads a shared
    closure cell per field.
    """

    subscription_id: str
    model_name: str
    filters: tuple[tuple[str, LiveFilterValue], ...]
    index_pair: tuple[str, LiveFilterValue] | None
    rest: tuple[tuple[str, LiveFilterValue], ...]
    callback: Callable[[Message], None]
    connection: LiveConnection | None

    def __init__(
        self,
        subscription_id: str,
        model_name: str,
        filters: tuple[tuple[str, LiveFilterValue], ...],
        index_pair: tuple[str, LiveFilterValue] | None,
        rest: tuple[tuple[str, LiveFilterValue], ...],
        callback: Callable[[Message], None],
        connection: LiveConnection | None,
    ) -> None:
        object_setattr(self, "subscription_id", subscription_id)
        object_setattr(self, "model_name", model_name)
        object_setattr(self, "filters", filters)
        object_setattr(self, "index_pair", index_pair)
        object_setattr(self, "rest", rest)
        object_setattr(self, "callback", callback)
        object_setattr(self, "connection", connection)


@dataclass(slots=True, init=False)
class _ModelSlot:
    """Every subscription on one model, indexed for delivery.

    The slot is the ONE subscriber of the model's channel, so a change reaches
    it whether it was published in this process or arrived from another one
    through the layer (a ``PgChannelLayer`` NOTIFY lands on the same local
    delivery). ``deliver`` then touches only the subscriptions the change can
    match: every unfiltered one, and for each field some subscription is
    indexed under, the one bucket keyed by the change's value of that field.
    A publish costs O(fields indexed + subscriptions that match), not
    O(subscriptions).

    Concurrency: ``deliver`` takes no lock. Every structure it reads is
    replaced whole, never mutated where a reader can see it: ``unfiltered``
    and ``index_keys`` are tuples swapped by one attribute store, and each
    ``buckets`` entry is a tuple replaced by one dict store (a dict read on
    3.14t does not take the dict's lock). Writers — ``add``/``remove`` —
    run under the owning ``LiveQuery``'s lock. A delivery racing a
    subscribe or an unwatch sees the subscription or does not; it never
    sees a torn bucket. ``key_refs`` and ``size`` are writer-only.
    """

    live: LiveQuery
    model_name: str
    channel: Channel
    channel_sub_id: int = 0
    unfiltered: tuple[_LiveSubscription, ...] = ()
    index_keys: tuple[str, ...] = ()
    buckets: dict[tuple[str, LiveFilterValue], tuple[_LiveSubscription, ...]] = (
        dataclass_field(default_factory=dict)
    )
    key_refs: dict[str, int] = dataclass_field(default_factory=dict)
    size: int = 0

    def __init__(self, live: LiveQuery, model_name: str, channel: Channel) -> None:
        # Written, not generated: the generated constructor reads a shared
        # closure cell per default factory.
        self.live = live
        self.model_name = model_name
        self.channel = channel
        self.channel_sub_id = 0
        self.unfiltered = ()
        self.index_keys = ()
        self.buckets = {}
        self.key_refs = {}
        self.size = 0

    def add(self, sub: _LiveSubscription) -> None:
        """Index ``sub``. Caller holds the LiveQuery lock."""
        pair = sub.index_pair
        if pair is None:
            self.unfiltered = (*self.unfiltered, sub)
        else:
            self.buckets[pair] = (*self.buckets.get(pair, ()), sub)
            key = pair[0]
            refs = self.key_refs.get(key, 0)
            self.key_refs[key] = refs + 1
            if refs == 0:
                self.index_keys = (*self.index_keys, key)
        self.size += 1

    def remove(self, sub: _LiveSubscription) -> None:
        """Drop ``sub`` from the index. Caller holds the LiveQuery lock."""
        pair = sub.index_pair
        if pair is None:
            self.unfiltered = tuple(s for s in self.unfiltered if s is not sub)
        else:
            remaining = tuple(s for s in self.buckets[pair] if s is not sub)
            if remaining:
                self.buckets[pair] = remaining
            else:
                del self.buckets[pair]
            key = pair[0]
            refs = self.key_refs[key] - 1
            if refs:
                self.key_refs[key] = refs
            else:
                del self.key_refs[key]
                self.index_keys = tuple(k for k in self.index_keys if k != key)
        self.size -= 1

    def deliver(self, msg: Message) -> None:
        """Hand ``msg`` to every subscription whose filter it matches.

        A filtered subscription matches when every filter field equals the
        change's field (a field the change does not carry reads as None). A
        change with no field data — a delete announced without the row —
        cannot be matched against a filter, so it reaches only unfiltered
        subscriptions. A subscription whose callback raises is removed: it
        cannot be delivered to, and keeping it would repeat the failure on
        every publish.
        """
        failed: list[_LiveSubscription] = []
        for sub in self.unfiltered:
            _call_subscriber(sub, msg, failed)
        index_keys = self.index_keys
        if index_keys:
            payload = msg.data
            change = payload.get("data") if isinstance(payload, dict) else None
            if isinstance(change, dict):
                buckets = self.buckets
                for key in index_keys:
                    try:
                        bucket = buckets.get((key, change.get(key)))
                    except TypeError:
                        # The field holds an unhashable value (a list, an
                        # object), which no scalar filter value equals.
                        continue
                    if bucket is None:
                        continue
                    for sub in bucket:
                        if _rest_matches(sub.rest, change):
                            _call_subscriber(sub, msg, failed)
        for sub in failed:
            self.live.unwatch(sub.subscription_id)


def _rest_matches(
    rest: tuple[tuple[str, LiveFilterValue], ...], change: dict[str, JSONValue]
) -> bool:
    """Whether every remaining filter pair equals the change's field."""
    for key, value in rest:
        if change.get(key) != value:
            return False
    return True


def _call_subscriber(
    sub: _LiveSubscription, msg: Message, failed: list[_LiveSubscription]
) -> None:
    """Call one subscriber; a raise marks it for removal instead of escaping."""
    try:
        sub.callback(msg)
    # One subscriber's failure must not stop delivery to the others, and there
    # is no caller to hand it to: the publisher announced a committed change.
    # The subscription is removed after the pass and the failure is logged.
    # blind-except: isolate and remove a failing live-query subscriber.
    except Exception as err:
        logger.warning(
            "LiveQuery subscription {sid} on {model} raised {err!r}; unwatched",
            sid=sub.subscription_id,
            model=sub.model_name,
            err=err,
        )
        failed.append(sub)


def _normalise_filters(
    model_name: str, filters: dict[str, LiveFilterValue] | None
) -> tuple[tuple[str, LiveFilterValue], ...]:
    """Validate a filter dict and return it as sorted ``(field, value)`` pairs.

    Raises:
        TypeError: a field name that is not a string, or a value that is not
            a hashable JSON scalar.
        ValueError: an empty field name, or a NaN value (equal to nothing, so
            the subscription could never receive a change).
    """
    if not filters:
        return ()
    pairs: list[tuple[str, LiveFilterValue]] = []
    for key, value in filters.items():
        if not isinstance(key, str):
            raise TypeError(
                f"LiveQuery.watch({model_name!r}) filter field names are "
                f"strings; got {type(key).__name__} {key!r}"
            )
        if not key:
            raise ValueError(
                f"LiveQuery.watch({model_name!r}) has a filter with an empty field name"
            )
        if not isinstance(value, _LIVE_FILTER_VALUE_TYPES):
            raise TypeError(
                f"LiveQuery.watch({model_name!r}) filter {key!r} is "
                f"{type(value).__name__}; a filter value is a str, int, float, "
                f"bool or None, compared by equality with the change's field"
            )
        if isinstance(value, float) and value != value:
            raise ValueError(
                f"LiveQuery.watch({model_name!r}) filter {key!r} is NaN, which "
                f"equals nothing: the subscription could never match a change"
            )
        pairs.append((key, value))
    pairs.sort(key=lambda pair: pair[0])
    return tuple(pairs)


@dataclass(slots=True, init=False)
class LiveConnection:
    """One client's live-query subscriptions, bounded and closed together.

    Obtain one per WebSocket from :meth:`LiveQuery.connection` and hold it
    with ``with``: leaving the block — the client disconnecting, the socket
    closing, the handler raising — unwatches every subscription it made, so a
    connection that is gone leaves no subscriber behind. At most
    ``max_subscriptions`` (``LIVEQUERY_MAX_SUBSCRIPTIONS_PER_CONNECTION``) at
    once; one more is refused with :class:`LiveSubscriptionLimitError`.
    """

    live: LiveQuery
    max_subscriptions: int
    _subscription_ids: set[str] = dataclass_field(default_factory=set)
    _closed: bool = False

    def __init__(self, live: LiveQuery, max_subscriptions: int) -> None:
        # Written, not generated: one is built per WebSocket connection, and
        # the generated constructor reads a shared closure cell per default
        # factory.
        self.live = live
        self.max_subscriptions = max_subscriptions
        self._subscription_ids = set()
        self._closed = False

    def watch(
        self,
        model_name: str,
        callback: Callable[[Message], None],
        filters: dict[str, LiveFilterValue] | None = None,
    ) -> str:
        """Subscribe this connection; see :meth:`LiveQuery.watch`."""
        return self.live._add(model_name, callback, filters, self)

    def unwatch(self, subscription_id: str) -> bool:
        """Remove one of this connection's subscriptions.

        Returns False for an id this connection does not hold.
        """
        with self.live._lock:
            owned = subscription_id in self._subscription_ids
        return owned and self.live.unwatch(subscription_id)

    def subscription_count(self) -> int:
        """How many subscriptions this connection holds now."""
        with self.live._lock:
            return len(self._subscription_ids)

    @property
    def closed(self) -> bool:
        """Whether :meth:`close` has run."""
        return self._closed

    def close(self) -> int:
        """Unwatch everything this connection holds; refuse any later watch.

        Idempotent. Returns how many subscriptions were removed.
        """
        with self.live._lock:
            self._closed = True
            ids = list(self._subscription_ids)
        removed = 0
        for subscription_id in ids:
            if self.live.unwatch(subscription_id):
                removed += 1
        return removed

    def __enter__(self) -> LiveConnection:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _admit(self, subscription_id: str) -> None:
        """Reserve a place for a new subscription. Caller holds the lock."""
        if self._closed:
            raise LiveConnectionClosedError(
                "this live connection is closed; its subscriptions are gone "
                "and it takes no new ones"
            )
        if len(self._subscription_ids) >= self.max_subscriptions:
            raise LiveSubscriptionLimitError(
                f"a live connection may hold {self.max_subscriptions} "
                f"subscriptions ({LIVEQUERY_LIMIT_SETTING}="
                f"{self.max_subscriptions}); refusing one more"
            )
        self._subscription_ids.add(subscription_id)


class LiveQuery:
    """Subscribe to model changes and receive real-time updates.

    Integrates with signals.py (pre/post_save, post_delete) to detect
    changes and push them to subscribed WebSocket clients.

    Usage:
        layer = InMemoryChannelLayer()
        live = LiveQuery(layer)

        # Every Post change, to a callback
        sub_id = live.watch("Post", on_post)

        # Only Comments on post 42
        sub_id = live.watch("Comment", on_comment, filters={"post_id": 42})

        # One client's subscriptions, bounded and unwatched together
        with live.connection() as conn:
            conn.watch("Comment", forward_to_ws, filters={"post_id": 42})
            ...  # serve the socket

        # Model-level handler, called with the ModelChange by the publisher
        @live.on_change("Post")
        async def handle_post_change(change: ModelChange):
            print(f"Post {change.pk} was {change.action}d")

        await live.notify_create("Post", 1, {"title": "Hello"})
        await live.notify_update("Post", 1, {"title": "Updated"}, ["title"])
        await live.notify_delete("Post", 1, {"title": "Updated"})

        live.unwatch(sub_id)

    Subscriber callbacks are plain functions called with the channel
    ``Message`` (its ``data`` is the change dict) on the delivering thread —
    hop onto an event loop with ``call_soon_threadsafe`` for socket work.
    """

    def __init__(self, layer: ChannelLayer):
        self.layer: ChannelLayer = layer
        self._subscriptions: dict[str, _LiveSubscription] = {}
        self._slots: dict[str, _ModelSlot] = {}
        # model_name -> ((callback, is_async), ...); coroutine-ness resolved
        # once at registration so _notify never calls iscoroutinefunction on
        # the hot path. Each entry is a tuple replaced whole under _lock, so a
        # publish reads it with one dict read and no lock.
        self._handlers: dict[str, tuple[tuple[Callable, bool], ...]] = {}
        # model_name -> the model's channel, so a publish reaches it without
        # ChannelLayer.channel() and the layer's lock. The layer hands out one
        # object per name for as long as it lives, and this map holds it, so
        # the entry is the model's channel for good — through the channel
        # leaving the layer when its last subscriber goes and coming back on
        # the next watch. Written under _lock, at most
        # _MODEL_CHANNEL_CACHE_MAX entries; read without it.
        self._model_channels: dict[str, Channel] = {}
        self._lock: threading.Lock = threading.Lock()

    def _model_channel(self, model_name: str) -> Channel:
        """The channel for a model's change events.

        Model channels keep no history: a change is delivered to whoever is
        subscribed when it happens, and nothing replays one, so a publish
        pairs no history append with its subscriber read and takes no lock.
        """
        ch = self._model_channels.get(model_name)
        if ch is not None:
            return ch
        ch = self._resolve_model_channel(model_name)
        with self._lock:
            if len(self._model_channels) < _MODEL_CHANNEL_CACHE_MAX:
                self._model_channels.setdefault(model_name, ch)
        return ch

    def _resolve_model_channel(self, model_name: str) -> Channel:
        """The model's channel from the layer, not remembered here.

        What ``watch`` uses: the model names a watch carries can come from a
        client (``/ws/live?models=...``), and a channel only a watch asked
        for leaves the layer with its last subscriber — remembering it here
        would keep one object per name any client ever sent.
        """
        return self.layer.channel(f"livequery:{model_name}", max_history=0)

    def watch(
        self,
        model_name: str,
        callback: Callable[[Message], None],
        filters: dict[str, LiveFilterValue] | None = None,
    ) -> str:
        """Subscribe ``callback`` to changes on a model.

        Args:
            model_name: Name of the model to watch.
            callback: Plain function called with the change ``Message`` for
                every change that matches ``filters``. A raise unwatches it.
            filters: Optional field -> value equalities. Only changes whose
                data matches all of them are delivered; a change carrying no
                data (a delete announced without the row) is not.

        Returns:
            Subscription ID for unwatch().
        """
        return self._add(model_name, callback, filters, None)

    def connection(self) -> LiveConnection:
        """A bounded, closable group of subscriptions for one client."""
        return LiveConnection(
            live=self,
            max_subscriptions=get_setting("LIVEQUERY_MAX_SUBSCRIPTIONS_PER_CONNECTION"),
        )

    def _add(
        self,
        model_name: str,
        callback: Callable[[Message], None],
        filters: dict[str, LiveFilterValue] | None,
        connection: LiveConnection | None,
    ) -> str:
        if not callable(callback):
            raise TypeError(
                f"LiveQuery.watch({model_name!r}) needs a callback to deliver "
                f"to; got {type(callback).__name__}"
            )
        require_sync_callable(callback, owner="LiveQuery.watch", param="callback")
        pairs = _normalise_filters(model_name, filters)
        sub = _LiveSubscription(
            subscription_id=uuid.uuid4().hex,
            model_name=model_name,
            filters=pairs,
            index_pair=pairs[0] if pairs else None,
            rest=pairs[1:],
            callback=callback,
            connection=connection,
        )
        channel = self._resolve_model_channel(model_name)
        with self._lock:
            if connection is not None:
                connection._admit(sub.subscription_id)
            slot = self._slots.get(model_name)
            if slot is None:
                slot = _ModelSlot(live=self, model_name=model_name, channel=channel)
                try:
                    # Makes the model's channel live on the layer, which can
                    # refuse it (ChannelLimitError): the connection's place is
                    # handed back so a refused watch holds nothing.
                    slot.channel_sub_id = channel.subscribe(slot.deliver)
                except BaseException:
                    if connection is not None:
                        connection._subscription_ids.discard(sub.subscription_id)
                    raise
                self._slots[model_name] = slot
            slot.add(sub)
            self._subscriptions[sub.subscription_id] = sub
        return sub.subscription_id

    def unwatch(self, subscription_id: str) -> bool:
        """Remove a live query subscription.

        Returns:
            True if subscription was found and removed.
        """
        with self._lock:
            sub = self._subscriptions.pop(subscription_id, None)
            if sub is None:
                return False
            if sub.connection is not None:
                sub.connection._subscription_ids.discard(subscription_id)
            slot = self._slots[sub.model_name]
            slot.remove(sub)
            if slot.size == 0:
                del self._slots[sub.model_name]
                slot.channel.unsubscribe(slot.channel_sub_id)
        return True

    def subscription_count(self) -> int:
        """Return the current number of active live-query subscriptions."""
        with self._lock:
            return len(self._subscriptions)

    def watched_models(self) -> list[str]:
        """Return the sorted names of the models with at least one subscription."""
        with self._lock:
            return sorted(self._slots)

    def on_change(self, model_name: str) -> Callable:
        """Decorator to register a change handler for a model.

        Usage:
            @live.on_change("Post")
            async def handle_post_change(change: ModelChange):
                print(f"Post {change.pk} was {change.action}d")
        """

        def decorator(func: Callable) -> Callable:
            entry = (func, inspect.iscoroutinefunction(func))
            with self._lock:
                self._handlers[model_name] = (
                    *self._handlers.get(model_name, ()),
                    entry,
                )
            return func

        return decorator

    async def _notify(self, change: ModelChange, db: Database | None) -> None:
        """Announce a change once the write it describes is visible.

        Inside a transaction on ``db`` (when omitted, the one this flow is in,
        on whichever handle it was opened) the
        publish and the ``on_change`` handlers run after its COMMIT and are
        dropped by a rollback: a subscriber told about a row it cannot read
        yet, or about a write that then rolls back, renders a change that
        does not exist. With no transaction open they run now.
        """
        await defer_effect(lambda: self._notify_now(change), db)

    async def _notify_now(self, change: ModelChange) -> None:
        """Publish a change and invoke handlers, at once."""
        channel = self._model_channel(change.model_name)

        change_dict = ws_frame(
            "model_change",
            model_name=change.model_name,
            action=change.action,
            pk=change.pk,
            timestamp=frame_time(change.timestamp),
        )
        if change.data is not None:
            change_dict["data"] = change.data
        if change.changed_fields is not None:
            change_dict["changed_fields"] = change.changed_fields

        await channel.publish(change_dict, sender="livequery")

        # Invoke registered on_change handlers (a tuple replaced whole on
        # registration: read without the lock).
        handlers = self._handlers.get(change.model_name, ())

        async_coros = []
        for handler, is_async in handlers:
            if is_async:
                async_coros.append(handler(change))
            else:
                handler(change)

        if async_coros:
            # return_exceptions=True so one failed on_change handler doesn't
            # abandon its siblings (bare gather cancels/detaches the rest,
            # leaking unretrieved exceptions). Log each failure; results discarded.
            results = await asyncio.gather(*async_coros, return_exceptions=True)
            for result in results:
                if isinstance(result, Exception):
                    logger.warning("on_change handler failed: {err!r}", err=result)

    async def notify_create(
        self,
        model_name: str,
        pk: int | str,
        data: dict[str, object],
        db: Database | None = None,
    ) -> None:
        """Notify subscribers of a model creation.

        Args:
            model_name: Model that was created.
            pk: Primary key of the new instance.
            data: Serialized fields of the new instance.
        """
        change = ModelChange(
            model_name=model_name,
            action="create",
            pk=pk,
            data=data,
            timestamp=utc_now(),
        )
        await self._notify(change, db)

    async def notify_update(
        self,
        model_name: str,
        pk: int | str,
        data: dict[str, object],
        changed_fields: list[str],
        db: Database | None = None,
    ) -> None:
        """Notify subscribers of a model update.

        Args:
            model_name: Model that was updated.
            pk: Primary key of the updated instance.
            data: Serialized fields after update.
            changed_fields: List of field names that changed.
        """
        change = ModelChange(
            model_name=model_name,
            action="update",
            pk=pk,
            data=data,
            changed_fields=changed_fields,
            timestamp=utc_now(),
        )
        await self._notify(change, db)

    async def notify_delete(
        self,
        model_name: str,
        pk: int | str,
        data: dict[str, object] | None = None,
        db: Database | None = None,
    ) -> None:
        """Notify subscribers of a model deletion.

        Args:
            model_name: Model that was deleted.
            pk: Primary key of the deleted instance.
            data: The deleted row's last serialized fields. Filtered
                subscriptions are matched against it; without it the delete
                reaches only unfiltered subscriptions, since nothing says
                which filters the row satisfied.
        """
        change = ModelChange(
            model_name=model_name,
            action="delete",
            pk=pk,
            data=data,
            timestamp=utc_now(),
        )
        await self._notify(change, db)


# A model change is announced on the thread that saved it and delivered on
# the thread that published or received it: a ModelChange per announcement,
# the LiveQuery and its model slot reached on every publish, the subscription
# records read per match. Pinned with their MRO and descriptors
# (hyperdjango.immortal), so building one and reading through its class take
# no reference count every thread shares.
pin_class(ModelChange)
pin_class(LiveQuery)
pin_class(_ModelSlot)
pin_class(_LiveSubscription)
pin_class(LiveConnection)


# ---------------------------------------------------------------------------
# ConnectionManager
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ConnectionInfo:
    """Information about an active WebSocket connection."""

    connection_id: str
    user_id: str | None
    ws: WebSocket
    connected_at: datetime
    rooms: set[str]  # rooms this connection is in
    metadata: dict[str, object]


class ConnectionManager:
    """Manage WebSocket connection lifecycle.

    Tracks all active connections, handles auth, and provides
    hooks for connect/disconnect events.

    Usage:
        layer = InMemoryChannelLayer()
        mgr = ConnectionManager(layer)

        # On WebSocket connect
        info = await mgr.connect(ws, user_id="user1")

        # Send to specific connection
        await mgr.send_to_connection(info.connection_id, {"type": "welcome"})

        # Send to all connections of a user
        count = await mgr.send_to_user("user1", {"type": "update"})

        # Broadcast to all connections
        total = await mgr.broadcast({"type": "announcement"})

        # On disconnect
        await mgr.disconnect(info.connection_id)
    """

    def __init__(
        self,
        layer: ChannelLayer,
        max_connections: int = 10000,
        max_metadata_keys: int = 32,
    ):
        self.layer: ChannelLayer = layer
        self._connections: dict[str, ConnectionInfo] = {}
        self._user_connections: dict[str, set[str]] = {}  # user_id -> {connection_ids}
        self._max_connections: int = max_connections
        self._max_metadata_keys: int = max_metadata_keys
        self._lock: threading.Lock = threading.Lock()
        # Each hook is stored as ONE (callable, is_async) tuple (or None) so the
        # callable and its cached coroutine-ness are published and read together
        # in a single atomic reference. Storing them as two separate fields let
        # a reader pair a freshly-set callable with the stale is_async flag
        # (async fn called without await, or `await None`). iscoroutinefunction
        # runs at assignment, not per event.
        self._on_connect_hook: tuple[Callable, bool] | None = None
        self._on_disconnect_hook: tuple[Callable, bool] | None = None

    @property
    def on_connect(self) -> Callable | None:
        """Hook invoked after a connection is registered: (ConnectionInfo) -> None."""
        hook = self._on_connect_hook
        return hook[0] if hook is not None else None

    @on_connect.setter
    def on_connect(self, fn: Callable | None) -> None:
        self._on_connect_hook = (fn, inspect.iscoroutinefunction(fn)) if fn else None

    @property
    def on_disconnect(self) -> Callable | None:
        """Hook invoked after a connection is removed: (ConnectionInfo) -> None."""
        hook = self._on_disconnect_hook
        return hook[0] if hook is not None else None

    @on_disconnect.setter
    def on_disconnect(self, fn: Callable | None) -> None:
        self._on_disconnect_hook = (fn, inspect.iscoroutinefunction(fn)) if fn else None

    async def connect(
        self,
        ws: WebSocket,
        user_id: str | None = None,
        metadata: dict[str, object] | None = None,
    ) -> ConnectionInfo:
        """Register a new WebSocket connection.

        Args:
            ws: The WebSocket instance.
            user_id: Optional authenticated user ID.
            metadata: Optional connection metadata.

        Returns:
            ConnectionInfo for the new connection.
        """
        actual_metadata = metadata or {}
        if len(actual_metadata) > self._max_metadata_keys:
            raise ValueError(
                f"Metadata has {len(actual_metadata)} keys, "
                f"max allowed is {self._max_metadata_keys}"
            )

        connection_id = uuid.uuid4().hex
        info = ConnectionInfo(
            connection_id=connection_id,
            user_id=user_id,
            ws=ws,
            connected_at=utc_now(),
            rooms=set(),
            metadata=actual_metadata,
        )

        with self._lock:
            if len(self._connections) >= self._max_connections:
                raise ConnectionError(
                    f"Maximum connections ({self._max_connections}) exceeded"
                )
            self._connections[connection_id] = info
            if user_id is not None:
                user_conns = self._user_connections.get(user_id)
                if user_conns is None:
                    user_conns = set()
                    self._user_connections[user_id] = user_conns
                user_conns.add(connection_id)

        # Snapshot the hook tuple ONCE so the callable and its is_async flag
        # can never be read torn against a concurrent reassignment.
        hook = self._on_connect_hook
        if hook is not None:
            fn, is_async = hook
            if is_async:
                await fn(info)
            else:
                fn(info)

        return info

    async def disconnect(self, connection_id: str) -> bool:
        """Unregister a WebSocket connection.

        Returns:
            True if the connection was found and removed.
        """
        with self._lock:
            info = self._connections.pop(connection_id, None)
            if info is None:
                return False
            if info.user_id is not None:
                user_conns = self._user_connections.get(info.user_id)
                if user_conns is not None:
                    user_conns.discard(connection_id)
                    if not user_conns:
                        del self._user_connections[info.user_id]

        # Snapshot the hook tuple ONCE (see connect()).
        hook = self._on_disconnect_hook
        if hook is not None:
            fn, is_async = hook
            if is_async:
                await fn(info)
            else:
                fn(info)

        return True

    def get_connection(self, connection_id: str) -> ConnectionInfo | None:
        """Get connection info by connection ID."""
        with self._lock:
            return self._connections.get(connection_id)

    def get_user_connections(self, user_id: str) -> list[ConnectionInfo]:
        """Get all connections for a user."""
        with self._lock:
            conn_ids = self._user_connections.get(user_id)
            if conn_ids is None:
                return []
            return [
                self._connections[cid] for cid in conn_ids if cid in self._connections
            ]

    def get_all_connections(self) -> list[ConnectionInfo]:
        """Get all active connections."""
        with self._lock:
            return list(self._connections.values())

    @property
    def connection_count(self) -> int:
        """Number of active connections."""
        with self._lock:
            return len(self._connections)

    async def send_to_connection(
        self, connection_id: str, data: dict[str, object]
    ) -> bool:
        """Send data to a specific connection.

        Returns:
            True if the connection was found and data was sent successfully.
            False if the connection was not found or the send failed
            (e.g., the WebSocket disconnected between lookup and send).
        """
        with self._lock:
            info = self._connections.get(connection_id)
        if info is None:
            return False

        try:
            await info.ws.send_json(data)
        # The peer may have disconnected between lookup and send; report failure
        # to the caller as return False (the documented contract).
        # blind-except: single-connection send failure is reported via return False.
        except Exception:
            logger.opt(exception=True).warning(
                "Failed to send to connection {connection_id}",
                connection_id=connection_id,
            )
            return False
        return True

    async def send_to_user(self, user_id: str, data: dict[str, object]) -> int:
        """Send data to all connections of a user.

        Returns:
            Number of connections data was sent to.
        """
        with self._lock:
            conn_ids = self._user_connections.get(user_id)
            if conn_ids is None:
                return 0
            infos = [
                self._connections[cid] for cid in conn_ids if cid in self._connections
            ]

        # Encode the identical payload ONCE, then fan it out as pre-encoded
        # bytes. Without this, each info.ws.send_json(data) re-runs
        # fast_json_dumps(data) per socket → N encodes of one payload. The
        # native WebSocket accepts pre-encoded UTF-8 text bytes via
        # _send_text_bytes (exactly what its send_json does internally); the
        # ASGI WebSocket takes the decoded str via send_text — both produce the
        # byte-identical frame send_json would have. Mirrors channels.py fan-out.
        payload = fast_json_dumps(data)
        count = 0
        for info in infos:
            try:
                ws = info.ws
                # dynamic-attr: ws may be our native WebSocket (exposes the _send_text_bytes fast path) or an ASGI WebSocket (does not) — a genuine cross-backend capability probe
                send_text_bytes = getattr(ws, "_send_text_bytes", None)
                if send_text_bytes is not None:
                    send_text_bytes(payload)
                else:
                    await ws.send_text(payload.decode())
                count += 1
            # One dead/disconnected connection must not abort delivery to the
            # user's other connections; the returned count reflects successes.
            # blind-except: per-user fan-out isolates one dead connection.
            except Exception:
                logger.opt(exception=True).warning(
                    "Failed to send to connection {connection_id} for user {user_id}",
                    connection_id=info.connection_id,
                    user_id=user_id,
                )
        return count

    async def broadcast(self, data: dict[str, object]) -> int:
        """Broadcast data to all active connections.

        Returns:
            Number of connections data was sent to.
        """
        with self._lock:
            infos = list(self._connections.values())

        # Encode ONCE, fan out pre-encoded bytes — see send_to_user for the
        # rationale. A broadcast to N sockets becomes 1 encode + N sends
        # instead of N encodes of one identical payload.
        payload = fast_json_dumps(data)
        count = 0
        for info in infos:
            try:
                ws = info.ws
                # dynamic-attr: ws may be our native WebSocket (exposes the _send_text_bytes fast path) or an ASGI WebSocket (does not) — a genuine cross-backend capability probe
                send_text_bytes = getattr(ws, "_send_text_bytes", None)
                if send_text_bytes is not None:
                    send_text_bytes(payload)
                else:
                    await ws.send_text(payload.decode())
                count += 1
            # One dead/disconnected connection must not abort the broadcast to
            # all other connections; the returned count reflects successes.
            # blind-except: broadcast fan-out isolates one dead connection.
            except Exception:
                logger.opt(exception=True).warning(
                    "Failed to broadcast to connection {connection_id}",
                    connection_id=info.connection_id,
                )
        return count


# ---------------------------------------------------------------------------
# WebSocket Rate Limiter
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class WSRateLimitConfig:
    """Configuration for WebSocket rate limiting: two limits, both enforced."""

    messages_per_second: int = 10
    messages_per_minute: int = 120


class WebSocketRateLimiter:
    """Per-connection message limits on the platform's in-process limiter.

    Two keys per connection on :func:`hyperdjango.ratelimit.in_process_limiter`
    -- ``messages_per_second`` per 1 s and ``messages_per_minute`` per 60 s --
    each the platform's windowed token bucket: the monotonic clock (a wall-clock
    step changes nothing), the ``RATELIMIT_MAX_BUCKETS`` cap (a connection that
    was never :meth:`reset` cannot grow the table without bound), and every
    refusal counted in ``hyperdjango_rate_limit_hits_total{backend="memory"}``.

    The per-second limit is asked first, so a message it refuses does not use
    up the connection's per-minute allowance.

    Usage:
        limiter = WebSocketRateLimiter()

        if limiter.check("conn_123"):
            process(message)
        else:
            await ws.send_json(error_frame("rate limited"))

        admission = limiter.admission("conn_123")  # .allowed/.remaining/.reset
        limiter.reset("conn_123")
    """

    def __init__(
        self,
        config: WSRateLimitConfig | None = None,
        limiter: InMemoryRateLimitBackend | None = None,
    ):
        self.config: WSRateLimitConfig = config or WSRateLimitConfig()
        self._limiter: InMemoryRateLimitBackend = (
            limiter if limiter is not None else in_process_limiter()
        )
        # Two limiters with different configurations share the process's
        # buckets; this instance's keys are its own.
        self._namespace: str = uuid.uuid4().hex

    def _keys(self, connection_id: str) -> tuple[str, str]:
        return (
            injective_join([self._namespace, connection_id, "second"]),
            injective_join([self._namespace, connection_id, "minute"]),
        )

    def admission(self, connection_id: str) -> Admission:
        """Count one message from ``connection_id``; the binding decision."""
        per_second, per_minute = self._keys(connection_id)
        second = admit_in_process(
            self._limiter, per_second, self.config.messages_per_second, 1
        )
        if not second.allowed:
            return second
        minute = admit_in_process(
            self._limiter, per_minute, self.config.messages_per_minute, 60
        )
        if not minute.allowed:
            return minute
        return Admission(
            allowed=True,
            remaining=min(second.remaining, minute.remaining),
            reset=max(second.reset, minute.reset),
        )

    def check(self, connection_id: str) -> bool:
        """Count one message; True if it is admitted."""
        return self.admission(connection_id).allowed

    def reset(self, connection_id: str) -> None:
        """Forget a connection's counts (call it when the connection closes)."""
        for key in self._keys(connection_id):
            self._limiter.reset(key)


# ---------------------------------------------------------------------------
# WebSocket Auth
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _DefaultWsAuth:
    """The one default resolver @ws_authenticated uses, and the secrets it was
    keyed by.

    A ``SessionAuth`` is an installation, not a value: constructing one writes
    the session cookie age onto the shared default store, registers the
    store's session-ending hook, offers the store to the auth-epoch authority
    and records it with the process-scope registry. Built per connection, all
    of that ran again on every WebSocket handshake. It is built once, and again
    only when the session secrets or the session cookie's name it was built
    from are no longer the configured ones.
    """

    secrets: tuple[str, ...] = ()
    cookie_name: str = ""
    auth: SessionAuth | None = None
    lock: threading.Lock = dataclass_field(default_factory=threading.Lock)


_default_ws_auth = _DefaultWsAuth()


def _default_ws_session_auth() -> SessionAuth:
    """The default SessionAuth verifier for @ws_authenticated — ONE per process.

    Built by :meth:`SessionAuth.from_settings` over the default session store —
    the SAME keys and store an application's own ``SessionAuth.from_settings``
    uses — so a WebSocket presents the same signed session cookie/token an HTTP
    request would, and it is resolved by the same ``SessionAuth.resolve``
    (signature, store lookup, password hash, authorization stamp).
    """
    secrets = tuple(deployment_secrets(SESSION_SECRETS))
    cookie_name = get_setting("SESSION_COOKIE_NAME")
    holder = _default_ws_auth
    auth = holder.auth
    if (
        auth is not None
        and holder.secrets == secrets
        and holder.cookie_name == cookie_name
    ):
        return auth
    with holder.lock:
        if (
            holder.auth is None
            or holder.secrets != secrets
            or holder.cookie_name != cookie_name
        ):
            # The one it replaces is not closed: closing unregisters the
            # default store's hook, which the application's own SessionAuth
            # over that store shares.
            holder.auth = SessionAuth.from_settings()
            holder.secrets = secrets
            holder.cookie_name = cookie_name
        return holder.auth


async def _resolve_ws_principal(
    ws: WebSocket,
    session_auth: SessionAuth | None,
    allow_insecure_raw_token: bool,
) -> object | None:
    """Resolve the VERIFIED principal for a WebSocket, or None if unauthenticated.

    The token is taken from ?token= (preferred) or the session cookie -- read
    from ``ws.cookies`` (the one cookie parser) under the verifier's
    ``cookie_name``, which is ``SESSION_COOKIE_NAME``: renaming the cookie
    moves HTTP, the upgrade guard and this decorator together. Unless the
    loudly-named dev-only raw-token mode is opted into, the token is answered
    by :meth:`SessionAuth.session_user` -- the resolution the HTTP middleware
    and the upgrade guard use. The raw client value is NEVER returned as an
    identity; only a store-backed SessionUser is.
    """
    auth = session_auth if session_auth is not None else _default_ws_session_auth()
    token = ws_auth_from_query(ws)
    if token is None:
        token = auth.session_cookie(ws.cookies)
    if token is None:
        return None

    if allow_insecure_raw_token:
        # DEV-ONLY, opt-in: trust the raw ?token=/cookie value as the principal
        # WITHOUT signature verification. NEVER enable in production — anyone can
        # send ?token=admin and be authenticated as "admin". The flag name is
        # deliberately loud and the secure path below is the default.
        logger.warning(
            "ws_authenticated: INSECURE allow_insecure_raw_token mode is active — "
            "client identity is NOT verified. Use only in development."
        )
        return token

    # Signature, store lookup (an unforgeable signature over a session id that
    # no longer exists is still rejected), password hash, the authorization
    # stamp, then the identity gate: a signed ANONYMOUS session (flash/cart
    # state) authenticates nobody and the connection closes 4001.
    return await auth.session_user(token)


def ws_authenticated(
    handler: Callable | None = None,
    *,
    session_auth: SessionAuth | None = None,
    allow_insecure_raw_token: bool = False,
) -> Callable:
    """Decorator requiring VERIFIED WebSocket authentication.

    The ?token= query value (preferred) or the session cookie is treated as a
    signed session token: it is HMAC-verified against the session signing key
    and looked up in the session store — the same verification guard_websocket()
    performs. On success the handler receives the VERIFIED ``SessionUser`` as
    its second argument; an unsigned/forged token is rejected with close 4001.

    Usage:
        @app.websocket("/ws/chat")
        @ws_authenticated
        async def chat(ws, user):        # user is a verified SessionUser
            await ws.accept()
            ...

        # Explicit verifier (app-configured signing key / store):
        @ws_authenticated(session_auth=my_session_auth)
        async def chat(ws, user): ...

    Args:
        handler: The WebSocket handler (supplied when used bare, ``@ws_authenticated``).
        session_auth: SessionAuth used to verify + look up the session. Defaults
            to one built from SECRET_KEY + the default store.
        allow_insecure_raw_token: DEV-ONLY. When True, the raw client-supplied
            token/cookie value is trusted as the principal WITHOUT verification.
            Never enable in production — it lets any client claim any identity.

    If verification fails, accepts then closes the WebSocket with code 4001
    (ASGI requires accept before close).
    """

    def _decorate(func: Callable) -> Callable:
        @functools.wraps(func)
        async def wrapper(ws: WebSocket, *args: object, **kwargs: object) -> object:
            # CSWSH defense first: reject a disallowed cross-origin handshake
            # before touching credentials (a hijacking page's WS never authenticates).
            if not is_ws_origin_allowed(ws):
                await ws.accept()
                await ws.close(code=4403, reason="Origin not allowed")
                return None
            user = await _resolve_ws_principal(
                ws, session_auth, allow_insecure_raw_token
            )
            if user is None:
                # ASGI requires accepting the WebSocket before closing it.
                # Sending close without accept causes protocol errors.
                await ws.accept()
                await ws.close(code=4001, reason="Authentication required")
                return None
            return await func(ws, user, *args, **kwargs)

        return wrapper

    # Bare form: @ws_authenticated. Parameterized form: @ws_authenticated(...).
    if handler is not None:
        return _decorate(handler)
    return _decorate


def ws_auth_from_query(ws: WebSocket) -> str | None:
    """Extract the raw, UNVERIFIED auth token from the query string: ?token=...

    SECURITY: the returned value is attacker-controlled input, NOT an
    authenticated identity. It must be signature-verified and resolved against
    the session store before use — see ``ws_authenticated``. Never treat this
    return value as a user id.

    Args:
        ws: WebSocket instance.

    Returns:
        Raw token string if present, None otherwise.

    Read through ``ws.query`` — the one query-string parser the handshake,
    ``Request`` and the native server share — so the token is the text the
    client's octets spell. A query string that is not UTF-8 is refused
    (``WebSocketQueryRefused``, closed 1007 by every serving path), never read
    with U+FFFD in place of what the client sent.
    """
    token = ws.query("token")
    return token or None
