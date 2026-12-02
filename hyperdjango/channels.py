"""
WebSocket pub/sub channels — named channels with subscribe, publish, broadcast.

Two-layer architecture:
1. **Channel** — named topic with subscribers, presence tracking, message history
2. **ChannelLayer** — backend for message transport (InMemory or PostgreSQL LISTEN/NOTIFY)

InMemoryChannelLayer: single-process, thread-safe, zero-latency
PgChannelLayer: multi-process via PostgreSQL LISTEN/NOTIFY, cross-server broadcast

Usage:
    from hyperdjango.channels import (
        Channel, ChannelGroup, InMemoryChannelLayer, PgChannelLayer,
        get_channel_layer, set_channel_layer,
    )

    # Single-process
    layer = InMemoryChannelLayer()

    # Multi-process (PostgreSQL)
    layer = PgChannelLayer(database_url="postgres://localhost/mydb")
    await layer.connect()

    # Subscribe
    channel = layer.channel("chat:room1")
    sub_id = channel.subscribe(callback)

    # Publish to all subscribers
    await channel.publish({"type": "message", "text": "Hello!"})

    # Presence
    channel.join(user_id="user42", metadata={"name": "Alice"})
    members = channel.presence()  # [{"user_id": "user42", "name": "Alice"}]
    channel.leave(user_id="user42")

    # Groups (fan-out to multiple channels)
    group = layer.group("notifications")
    group.add("user:1")
    group.add("user:2")
    await group.publish({"type": "alert", "text": "System update"})

    # History
    recent = channel.history(limit=50)
"""

import asyncio
import contextlib
import inspect
import threading
import time
import uuid as _uuid
import weakref
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from hyperdjango import listen as listen_hub
from hyperdjango.clock import unix_time, utc_now
from hyperdjango.conf import get_setting, split_search_path
from hyperdjango.database import Database, transaction_db
from hyperdjango.digits import ascii_digits
from hyperdjango.enums import StrEnum
from hyperdjango.extensions import require_async_callable
from hyperdjango.immortal import object_setattr, pin_class
from hyperdjango.logging import logger
from hyperdjango.migrations import provision_tables
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Index, Model
from hyperdjango.native import fast_json_dumps, fast_json_loads
from hyperdjango.native._crypto import sha256_hex_truncated
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.threadstart import platform_thread
from hyperdjango.types import JSONValue
from hyperdjango.validation.core.coercion import format_datetime, parse_datetime
from hyperdjango.websocket import (
    GOING_AWAY_CLOSE_CODE,
    WebSocket,
    WebSocketDisconnect,
    ZigWebSocket,
)
lazy from hyperdjango.app import HyperApp

#: The close reason a WebSocket served by :func:`websocket_channel_handler`
#: gets (with 1001, going away) when the layer removes its channel.
CHANNEL_REMOVED_REASON = "channel removed"

# ── Native telemetry metrics (P5.2) ────────────────────────────────────────

_channels_published = _tel_metrics.Counter(
    "hyperdjango_channels_published_total",
    "Total pub/sub messages published across all channels",
)
_channels_subscribers = _tel_metrics.Gauge(
    "hyperdjango_channels_subscribers",
    "Current number of active channel subscriptions",
)

# ---------------------------------------------------------------------------
# The WebSocket frame
# ---------------------------------------------------------------------------


def ws_frame(kind: str, /, **fields: JSONValue) -> dict[str, JSONValue]:
    """The platform's one WebSocket frame: a JSON object whose string
    ``type`` names it, its fields beside it — ``{"type": "wake", "cursor":
    12}``. Every frame a server sends is built here or by :func:`error_frame`
    (``tests/test_ws_frames_one_envelope.py``), and a client's frame is read
    by the same key (:func:`ws_pump` dispatches on it). A frame that carries
    an instant carries it as ISO 8601 text (:func:`frame_time`), never an
    epoch number or ``str(datetime)``.

    ``type`` among ``fields`` is refused: the kind is the first argument.
    """
    if "type" in fields:
        raise TypeError("ws_frame: the frame's type is its first argument")
    frame: dict[str, JSONValue] = {"type": kind}
    frame.update(fields)
    return frame


def error_frame(detail: str) -> dict[str, JSONValue]:
    """The frame a server answers a refused or failed client frame with:
    ``{"type": "error", "detail": ...}`` — ``detail`` as the HTTP error
    contract names it."""
    return {"type": "error", "detail": detail}


def frame_time(moment: datetime) -> str:
    """An instant as a frame carries it: ISO 8601 with its offset. A naive
    datetime names no instant and is refused."""
    if moment.tzinfo is None:
        raise ValueError("frame_time: a naive datetime names no instant")
    return format_datetime(moment)


# ---------------------------------------------------------------------------
# Message
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False)
class Message:
    """A channel message with metadata.

    `slots=True` drops the `__dict__` per instance — smaller memory
    footprint AND faster `__init__` (no dict creation). Matters on
    the channel publish hot path where every publish allocates one
    Message; at 300K publish/s on a single-subscriber channel the
    instance alloc is a visible chunk of self time.

    The constructor is written, not generated: every publish builds one on
    whichever thread published, and a generated frozen constructor reads a
    closure cell per field (and one for the timestamp's factory) that every
    thread shares. ``timestamp`` (an aware datetime) defaults to the time
    of construction.

    On a socket a message is the frame ``{"type": "message", "channel",
    "data", "timestamp", "sender"?}`` (:meth:`to_json`), its timestamp ISO
    8601; :meth:`from_json` reads that frame back to the same message.
    """

    channel: str
    data: JSONValue
    timestamp: datetime
    sender: str | None

    # Lazy one-time serialization cache. A single broadcast fans one Message
    # out to N subscribers; without this, each subscriber re-encodes identical
    # bytes (N encodes + N dict builds). Excluded from repr/compare/hash — it's
    # a memo, not state. Set via object.__setattr__ (the dataclass is frozen).
    # A broadcast becomes 1 encode + N sends.
    _json_bytes: bytes | None = field(repr=False, compare=False)

    def __init__(
        self,
        channel: str,
        data: JSONValue,
        timestamp: datetime | None = None,
        sender: str | None = None,
    ) -> None:
        object_setattr(self, "channel", channel)
        object_setattr(self, "data", data)
        object_setattr(self, "timestamp", utc_now() if timestamp is None else timestamp)
        object_setattr(self, "sender", sender)
        object_setattr(self, "_json_bytes", None)

    def to_json_bytes(self) -> bytes:
        """Serialize to UTF-8 JSON bytes, encoding at most once per Message."""
        cached = self._json_bytes
        if cached is not None:
            return cached
        result = fast_json_dumps(self.frame())
        if not isinstance(result, bytes):
            result = result.encode("utf-8")
        # dynamic-attr: Message is a frozen dataclass — object.__setattr__ is the only way to populate the one-time _json_bytes cache
        object_setattr(self, "_json_bytes", result)
        return result

    def frame(self) -> dict[str, JSONValue]:
        """The message as a WebSocket frame (:func:`ws_frame`)."""
        if self.sender is None:
            return ws_frame(
                "message",
                channel=self.channel,
                data=self.data,
                timestamp=frame_time(self.timestamp),
            )
        return ws_frame(
            "message",
            channel=self.channel,
            data=self.data,
            timestamp=frame_time(self.timestamp),
            sender=self.sender,
        )

    def to_json(self) -> str:
        """Serialize to JSON string (backed by the one-time byte cache)."""
        return self.to_json_bytes().decode("utf-8")

    @classmethod
    def from_json(cls, raw: str | bytes) -> Message:
        """Deserialize from JSON string."""
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        return _message_from_obj(fast_json_loads(raw))


# ---------------------------------------------------------------------------
# Subscription
# ---------------------------------------------------------------------------

_sub_counter = 0
_sub_lock = threading.Lock()


def _next_sub_id() -> int:
    global _sub_counter
    with _sub_lock:
        _sub_counter += 1
        return _sub_counter


@dataclass
class Subscription:
    """A subscriber registration on a channel."""

    id: int
    callback: Callable
    channel_name: str
    filter_fn: Callable | None = None
    # Coroutine-ness resolved once at subscribe() time — iscoroutinefunction is
    # costly to call per-subscriber on every publish.
    is_async: bool = False
    # Called once, after the layer's locks are released, when the layer
    # removes the channel while this subscription is registered
    # (``ChannelLayer.remove_channel``): the subscriber learns its channel
    # ended instead of waiting for messages that will never come.
    on_removed: Callable[[], None] | None = None


# ---------------------------------------------------------------------------
# Channel
# ---------------------------------------------------------------------------


class ChannelLimitError(RuntimeError):
    """A channel would have become live past ``CHANNELS_MAX_LIVE``.

    A live channel is one the layer holds: it has a subscriber, a present
    user, or was created with ``retain=True``. Channel names are routinely
    chosen by clients (a room id, a ticket id), so the number a layer holds
    at once is bounded, and the subscribe or join that would pass the bound
    is refused with this error naming the setting and its value.
    """


#: The setting that bounds how many channels one layer holds live at once.
CHANNELS_LIMIT_SETTING = "CHANNELS_MAX_LIVE"


@dataclass(init=False)
class Channel:
    """A named pub/sub channel with subscribers, presence, and history.

    Thread-safe. Subscribers receive messages via callbacks.

    Lifetime follows the subscribers. The layer holds a channel — lists it,
    routes cross-process deliveries to it, counts it against
    ``CHANNELS_MAX_LIVE`` — only while it is live: it has a subscriber or a
    present user, or it was created with ``retain=True``. The subscribe or
    join that makes it live registers it with the layer; the unsubscribe or
    leave that empties it removes it. Between those, a channel is an
    ordinary object: it lives as long as some code holds it, and the layer
    hands every caller asking for the same name that same object for as long
    as it lives, so a handle kept across a removal is still the channel of
    its name — subscribing through it makes it live again.

    History is the live channel's: a message is kept in it only when
    published while the channel is live, and a removal drops it, so a
    subscriber arriving after the channel emptied starts from an empty
    history. ``subscribe_with_history`` stays exactly-once across a removal
    and return, because the one object per name carries both the history
    and the subscribers under the one lock. A channel whose history must
    outlive its subscribers is created with ``retain=True``.
    """

    name: str
    layer: ChannelLayer
    max_history: int = 100
    auth_fn: Callable | None = None
    # Held by the layer even with nobody subscribed, history and all: for a
    # channel the application names itself and wants replayed to whoever
    # subscribes next. Counts against CHANNELS_MAX_LIVE like any live one.
    retain: bool = False

    # Internal state
    _subscribers: dict[int, Subscription] = field(
        default_factory=dict, init=False, repr=False
    )
    # What a delivery reads: the subscribers as an immutable tuple, replaced
    # whole under ``_lock`` by every subscribe/unsubscribe. A delivery takes
    # it with one attribute load and no lock, so deliveries from many threads
    # do not queue on the channel's mutex; a publish still reads it under the
    # lock, together with its history append (see subscribe_with_history).
    _subscriber_snapshot: tuple[Subscription, ...] = field(
        default=(), init=False, repr=False
    )
    _presence: dict[str, dict[str, str | float]] = field(
        default_factory=dict, init=False, repr=False
    )
    # Per-user connection count so a user with multiple live connections (tabs,
    # devices) stays "present" until the LAST one leaves — a plain pop() marked
    # them offline the moment any single connection closed.
    _presence_refs: dict[str, int] = field(default_factory=dict, init=False, repr=False)
    _history: deque = field(default=None, init=False, repr=False)
    _lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )
    # Whether the layer holds this channel (it is in ``layer._channels``).
    # Changed only with the layer's lock AND this channel's lock held, so it
    # is stable under either: a subscribe that reads it True under this
    # channel's lock registers on a channel no removal can take away until
    # the lock is released, and the removal re-reads the subscribers under
    # the same lock before it lets the channel go.
    _live: bool = field(default=False, init=False, repr=False)

    def __init__(
        self,
        name: str,
        layer: ChannelLayer,
        max_history: int = 100,
        auth_fn: Callable | None = None,
        retain: bool = False,
    ) -> None:
        # Written, not generated: a publish on a name no object is held for
        # builds one (a publisher-only node, a group's members), and the
        # generated constructor reads a shared closure cell per default
        # factory on every build.
        self.name = name
        self.layer = layer
        self.max_history = max_history
        self.auth_fn = auth_fn
        self.retain = retain
        self._subscribers = {}
        self._subscriber_snapshot = ()
        self._presence = {}
        self._presence_refs = {}
        self._history = deque(maxlen=max_history)
        self._lock = threading.Lock()
        self._live = False

    def _new_subscription(
        self,
        callback: Callable,
        filter_fn: Callable | None,
        user_id: str | None,
        on_removed: Callable[[], None] | None,
    ) -> Subscription:
        """Check ``auth_fn`` and build the subscription ``callback`` asks for."""
        if self.auth_fn and not self.auth_fn(self.name, user_id):
            raise PermissionError(
                f"Access denied to channel '{self.name}' for user '{user_id}'"
            )
        return Subscription(
            id=_next_sub_id(),
            callback=callback,
            channel_name=self.name,
            filter_fn=filter_fn,
            is_async=inspect.iscoroutinefunction(callback),
            on_removed=on_removed,
        )

    def _add_subscriber_locked(self, sub: Subscription) -> None:
        """Register ``sub``. Caller holds ``_lock`` and the channel is live."""
        self._subscribers[sub.id] = sub
        self._subscriber_snapshot = tuple(self._subscribers.values())

    def _idle_locked(self) -> bool:
        """Live, not retained, and nobody subscribed or present. Holds ``_lock``."""
        return (
            self._live
            and not self.retain
            and not self._subscribers
            and not self._presence_refs
        )

    def _register(self, sub: Subscription, history_limit: int) -> list[Message]:
        """Register ``sub`` on this channel, making it live if it is not.

        Returns the last ``history_limit`` messages, read in the same lock
        acquisition that registers ``sub`` (see subscribe_with_history).
        """
        with self._lock:
            if self._live:
                return self._register_locked(sub, history_limit)
        return self.layer._attach(
            self, lambda: self._register_locked(sub, history_limit)
        )

    def _register_locked(self, sub: Subscription, history_limit: int) -> list[Message]:
        """Snapshot history and register ``sub``. Caller holds ``_lock``."""
        history = list(self._history)[-history_limit:] if history_limit > 0 else []
        self._add_subscriber_locked(sub)
        return history

    def subscribe(
        self,
        callback: Callable,
        filter_fn: Callable | None = None,
        user_id: str | None = None,
        on_removed: Callable[[], None] | None = None,
    ) -> int:
        """Subscribe to this channel. Returns subscription ID.

        Args:
            callback: Called with (Message) for each published message.
            filter_fn: Optional filter — callback(message) -> bool. Only deliver if True.
            user_id: Optional user ID for auth check.
            on_removed: Called once if the layer removes the channel while
                this subscription is registered (``remove_channel``).

        Raises:
            PermissionError: If auth_fn is set and denies access.
            ChannelLimitError: The channel was not live and the layer already
                holds ``CHANNELS_MAX_LIVE`` live channels.
        """
        sub = self._new_subscription(callback, filter_fn, user_id, on_removed)
        self._register(sub, 0)
        _channels_subscribers.inc(1)
        return sub.id

    def subscribe_with_history(
        self,
        callback: Callable,
        filter_fn: Callable | None = None,
        user_id: str | None = None,
        history_limit: int = 50,
        on_removed: Callable[[], None] | None = None,
    ) -> tuple[int, list[Message]]:
        """Atomically snapshot history AND register the subscriber under one lock.

        Returns ``(sub_id, history_snapshot)``. ``on_removed`` is as in
        :meth:`subscribe`.

        This closes the subscribe-then-replay double-delivery race: with the
        two-step ``subscribe()`` + ``history()`` sequence, a message published
        in between is BOTH queued to the fresh subscriber's callback AND present
        in the replayed history, so the client receives it twice (and possibly
        out of order). Because publish() appends-to-history and snapshots
        subscribers under this same lock, taking the snapshot and registering
        the subscriber in one acquisition makes every message exactly-once:
        anything already in the snapshot was published before we registered
        (so it was NOT queued to us), and anything published afterwards is
        queued to us (so it is NOT in the snapshot).

        The same holds across the channel's removal and return: a channel
        made live by this call registers in the lock acquisition that takes
        the snapshot, and its history is empty — nothing is kept while a
        channel is not live, and a removal drops what was.
        """
        sub = self._new_subscription(callback, filter_fn, user_id, on_removed)
        history = self._register(sub, history_limit)
        _channels_subscribers.inc(1)
        return sub.id, history

    def unsubscribe(self, sub_id: int) -> bool:
        """Remove a subscription. Returns True if found.

        The last subscriber leaving a channel nobody is present on removes it
        from the layer, unless it was created with ``retain=True``.
        """
        with self._lock:
            removed = self._subscribers.pop(sub_id, None) is not None
            if removed:
                self._subscriber_snapshot = tuple(self._subscribers.values())
            idle = removed and self._idle_locked()
        if removed:
            _channels_subscribers.dec(1)
        if idle:
            self.layer._detach_if_idle(self)
        return removed

    async def publish(
        self,
        data: JSONValue,
        sender: str | None = None,
        *,
        db: Database | None = None,
    ):
        """Publish a message to all subscribers on this channel.

        Also publishes through the channel layer for cross-process delivery.

        Inside a transaction — on ``db``, or when that is omitted the one this
        flow is in, on whichever handle it was opened — the message goes out when the transaction COMMITS and is
        dropped if it rolls back (a SAVEPOINT that rolls back drops what was
        published inside it). A publish is how a write is announced to
        listeners, and a ``PgChannelLayer`` NOTIFY rides its own connection,
        so it is never part of the caller's transaction: sent inline it tells
        every subscriber about rows nobody else can read yet, and about rows a
        rollback then erases. With no transaction open it is sent now.
        """
        target = transaction_db(db)
        if target is not None:
            target.on_commit(lambda: self._publish_now(data, sender))
            return
        await self._publish_now(data, sender)

    def publish_from_thread(self, data: JSONValue, sender: str | None = None) -> None:
        """Publish from a thread that runs no event loop — a watcher, a worker.

        Runs :meth:`publish` to completion on a private loop, so every
        subscriber has been handed the message when this returns (a
        :class:`ChannelBridge` subscriber passes it on to its consumer's
        loop). A thread that is running a loop awaits :meth:`publish`
        instead; this refuses there rather than block that loop.
        """
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(self.publish(data, sender))
            return
        raise RuntimeError(
            f"Channel {self.name!r}: publish_from_thread on a thread running an "
            "event loop; await publish() there"
        )

    async def _publish_now(self, data: JSONValue, sender: str | None) -> None:
        """Deliver locally and propagate through the layer, at once."""
        msg = Message(channel=self.name, data=data, sender=sender)

        if self.max_history:
            # Store in history + snapshot subscribers in one lock acquisition:
            # what subscribe_with_history's exactly-once rests on. History is
            # kept only while the channel is live — a channel nobody holds
            # keeps nothing for nobody.
            with self._lock:
                if self._live:
                    self._history.append(msg)
                subs = self._subscriber_snapshot
        else:
            # No history to pair with: the snapshot is an immutable tuple
            # replaced whole, so one attribute load reads a complete set and
            # publishers from many threads do not queue on the mutex.
            subs = self._subscriber_snapshot

        _channels_published.inc(1)

        # Deliver to local subscribers
        await self._deliver_to(subs, msg)

        # Propagate through layer (for PgChannelLayer cross-process)
        await self.layer._propagate(msg)

    async def _deliver(self, msg: Message):
        """Deliver a message to local subscribers (used by PgChannelLayer._receive).

        Lock-free: the subscriber snapshot is an immutable tuple replaced whole
        on every subscribe/unsubscribe, so one attribute load reads a complete
        set. No history is written here, so nothing pairs with the read.
        """
        await self._deliver_to(self._subscriber_snapshot, msg)

    async def _deliver_to(self, subs: tuple[Subscription, ...], msg: Message):
        """Deliver a message to a list of subscribers.

        Async callbacks are gathered in parallel for fan-out performance.
        Sync callbacks are called sequentially.
        """
        async_tasks = []
        for sub in subs:
            try:
                if sub.filter_fn and not sub.filter_fn(msg):
                    continue

                if sub.is_async:
                    async_tasks.append(sub.callback(msg))
                else:
                    sub.callback(msg)
            # Fan-out delivery: one subscriber's callback/filter_fn raising must
            # not abort delivery to the remaining subscribers.
            # blind-except: isolate per-subscriber failures during broadcast.
            except Exception as e:
                logger.warning(
                    "Channel {name}: subscriber error: {err}", name=self.name, err=e
                )

        if async_tasks:
            if len(async_tasks) == 1:
                try:
                    await async_tasks[0]
                # A single async subscriber's coroutine failing is isolated
                # per-subscriber (the multi-task branch below uses
                # gather(return_exceptions=True) for the same reason).
                # blind-except: isolate per-subscriber failures during fan-out.
                except Exception as e:
                    logger.warning(
                        "Channel {name}: async subscriber error: {err}",
                        name=self.name,
                        err=e,
                    )
            else:
                results = await asyncio.gather(*async_tasks, return_exceptions=True)
                for result in results:
                    if isinstance(result, Exception):
                        logger.warning(
                            "Channel {name}: async subscriber error: {err}",
                            name=self.name,
                            err=result,
                        )

    def join(self, user_id: str, metadata: dict | None = None):
        """Add a user to presence tracking.

        ``metadata`` is caller/client-supplied presence data (display name,
        avatar, etc.). The authoritative ``user_id`` and ``joined_at`` are
        applied AFTER the metadata spread so metadata can never override them —
        otherwise a client passing ``metadata={"user_id": "someone_else"}`` would
        spoof its presence identity in the "who's online" list.

        A present user keeps the channel live, as a subscriber does; joining a
        channel that is not live registers it with the layer (and can raise
        ``ChannelLimitError``).
        """
        with self._lock:
            if self._live:
                self._join_locked(user_id, metadata)
                return
        self.layer._attach(self, lambda: self._join_locked(user_id, metadata))

    def _join_locked(self, user_id: str, metadata: dict | None) -> None:
        """Record one connection of ``user_id`` as present. Holds ``_lock``."""
        # Preserve the original "online since" across additional connections
        # for the same user (a second tab shouldn't reset joined_at).
        existing = self._presence.get(user_id)
        joined_at = existing["joined_at"] if existing else unix_time()
        self._presence[user_id] = {
            **(metadata or {}),
            "user_id": user_id,
            "joined_at": joined_at,
        }
        self._presence_refs[user_id] = self._presence_refs.get(user_id, 0) + 1

    def leave(self, user_id: str) -> bool:
        """Drop one connection for a user from presence tracking.

        Refcounted: the user stays present until their LAST connection leaves, so
        closing one of several tabs/devices doesn't falsely mark them offline.
        Returns True if the user was present (tracked) before this call. The
        last present user leaving a channel nobody subscribes to removes it
        from the layer, as the last unsubscribe does.
        """
        with self._lock:
            n = self._presence_refs.get(user_id, 0)
            if n > 1:
                # Other live connections remain — keep the user present.
                self._presence_refs[user_id] = n - 1
                return True
            self._presence_refs.pop(user_id, None)
            was_present = self._presence.pop(user_id, None) is not None
            idle = was_present and self._idle_locked()
        if idle:
            self.layer._detach_if_idle(self)
        return was_present

    def presence(self) -> list[dict[str, str | float]]:
        """Get current presence list."""
        with self._lock:
            return list(self._presence.values())

    def presence_count(self) -> int:
        """Get number of present users."""
        with self._lock:
            return len(self._presence)

    def history(self, limit: int = 50) -> list[Message]:
        """Get recent message history."""
        with self._lock:
            items = list(self._history)
        return items[-limit:]

    def subscriber_count(self) -> int:
        """Get number of active subscribers."""
        with self._lock:
            return len(self._subscribers)

    def clear_history(self):
        """Clear message history."""
        with self._lock:
            self._history.clear()

    def stats(self) -> dict[str, str | int]:
        """Get channel statistics."""
        with self._lock:
            return {
                "name": self.name,
                "subscribers": len(self._subscribers),
                "presence": len(self._presence),
                "history_size": len(self._history),
                "max_history": self.max_history,
            }

    def clear_presence(self):
        """Clear all presence entries (a channel left empty is removed)."""
        with self._lock:
            self._presence.clear()
            self._presence_refs.clear()
            idle = self._idle_locked()
        if idle:
            self.layer._detach_if_idle(self)


# ---------------------------------------------------------------------------
# Channel Group (fan-out)
# ---------------------------------------------------------------------------


@dataclass(init=False)
class ChannelGroup:
    """A group of channels for fan-out publishing.

    Publish once → deliver to all channels in the group.

    Lifetime follows the members, as a channel's follows its subscribers:
    the layer holds a group — lists it in ``group_names()``, counts it against
    ``CHANNELS_MAX_LIVE`` — only while it has a member. The ``add`` that gives
    it its first member registers it; the ``discard`` that takes its last
    removes it. Between those it is an ordinary object, and ``layer.group(name)``
    hands every caller the same one while it lives, so a group held across
    its removal is still the group of its name.

    Usage:
        group = layer.group("notifications")
        group.add("user:1")
        group.add("user:2")
        await group.publish({"text": "Hello all!"})
    """

    name: str
    layer: ChannelLayer
    _members: set[str] = field(default_factory=set, init=False, repr=False)
    _lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )
    # Whether the layer holds this group (it is in ``layer._groups``). Changed
    # only with the layer's lock AND this group's lock held (see Channel._live).
    _live: bool = field(default=False, init=False, repr=False)

    def __init__(self, name: str, layer: ChannelLayer) -> None:
        # Written, not generated (see Channel.__init__).
        self.name = name
        self.layer = layer
        self._members = set()
        self._lock = threading.Lock()
        self._live = False

    def add(self, channel_name: str):
        """Add a channel to this group.

        Adding the first member registers the group with the layer, and can
        raise ``ChannelLimitError`` when the layer already holds
        ``CHANNELS_MAX_LIVE`` groups.
        """
        with self._lock:
            if self._live:
                self._members.add(channel_name)
                return
        self.layer._attach_group(self, lambda: self._members.add(channel_name))

    def discard(self, channel_name: str):
        """Remove a channel from this group; the last one removes the group."""
        with self._lock:
            self._members.discard(channel_name)
            idle = self._live and not self._members
        if idle:
            self.layer._detach_group_if_idle(self)

    def members(self) -> set[str]:
        """Get set of channel names in this group."""
        with self._lock:
            return set(self._members)

    async def publish(self, data: JSONValue, sender: str | None = None):
        """Publish to all channels in this group (parallel fan-out).

        Per-channel failures are isolated (mirrors Channel._deliver_to): one
        member channel whose publish raises — e.g. a PgChannelLayer NOTIFY
        failing — must not abort delivery to the rest of the group, or a single
        bad channel would drop the whole fan-out (every other member's message).
        """
        with self._lock:
            names = list(self._members)

        tasks = [
            self.layer.channel(name).publish(data, sender=sender) for name in names
        ]
        if tasks:
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for name, result in zip(names, results):
                if isinstance(result, Exception):
                    logger.warning(
                        "Group {group}: publish to channel {name} failed: {err}",
                        group=self.name,
                        name=name,
                        err=result,
                    )

    def size(self) -> int:
        """Number of channels in group."""
        with self._lock:
            return len(self._members)


# ---------------------------------------------------------------------------
# Channel Layer (abstract)
# ---------------------------------------------------------------------------


def _set_retained(ch: Channel) -> None:
    """Mark ``ch`` retained. Runs under the layer's and the channel's locks."""
    ch.retain = True


#: The readiness name an installed channel layer is reported under
#: (:meth:`ChannelLayer.install`).
CHANNEL_LAYER_READINESS = "channel_layer"


@dataclass
class ChannelLayer:
    """Base channel layer — manages channels and groups.

    Holds a channel only while it is live (see :class:`Channel`): the live
    set is what ``channel_names()`` lists, what a cross-process delivery is
    routed to, and what ``CHANNELS_MAX_LIVE`` bounds. Every channel object
    still alive anywhere is also indexed weakly by name, so ``channel(name)``
    returns the same object to every caller while one lives — there is never
    a second object for a name for a subscribe and a publish to split across.
    """

    # The live channels. Written under ``_lock`` (and the channel's lock);
    # read without it by the cross-process delivery path, a dict read that
    # takes no lock.
    _channels: dict[str, Channel] = field(default_factory=dict, init=False, repr=False)
    # Every Channel object still referenced anywhere, by name. Weak: a
    # channel nobody holds and the layer does not hold is garbage, and its
    # entry goes with it.
    _handles: weakref.WeakValueDictionary[str, Channel] = field(
        default_factory=weakref.WeakValueDictionary, init=False, repr=False
    )
    # The live groups (with a member). Written under ``_lock`` and the
    # group's lock, as ``_channels`` is.
    _groups: dict[str, ChannelGroup] = field(
        default_factory=dict, init=False, repr=False
    )
    # Every ChannelGroup object still referenced anywhere, by name (weak, as
    # ``_handles`` is for channels).
    _group_handles: weakref.WeakValueDictionary[str, ChannelGroup] = field(
        default_factory=weakref.WeakValueDictionary, init=False, repr=False
    )
    _lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )
    default_history_size: int = 100

    def channel(
        self,
        name: str,
        *,
        max_history: int | None = None,
        auth_fn: Callable | None = None,
        retain: bool = False,
    ) -> Channel:
        """Get the channel named ``name``, creating it if no object for it lives.

        ``max_history``, ``auth_fn`` and ``retain`` configure a channel this
        call creates; a channel that already exists keeps its own, except that
        ``retain=True`` retains it (makes it live now, and keeps it live with
        nobody subscribed — raising ``ChannelLimitError`` past the bound).
        """
        with self._lock:
            ch = self._handles.get(name)
            if ch is None:
                ch = Channel(
                    name=name,
                    layer=self,
                    max_history=(
                        self.default_history_size
                        if max_history is None
                        else max_history
                    ),
                    auth_fn=auth_fn,
                )
                self._handles[name] = ch
        if retain and not ch.retain:
            self._attach(ch, lambda: _set_retained(ch))
        return ch

    def _attach[T](self, ch: Channel, register_locked: Callable[[], T]) -> T:
        """Make ``ch`` live and run ``register_locked`` in the same step.

        ``register_locked`` runs with the layer's lock and the channel's lock
        both held, after ``ch`` is live, so what it registers (a subscriber, a
        present user) cannot be raced by a removal: the removal takes the same
        two locks and re-reads the channel before it lets it go.

        Raises:
            ChannelLimitError: ``ch`` was not live and the layer already holds
                ``CHANNELS_MAX_LIVE`` live channels.
        """
        limit = get_setting("CHANNELS_MAX_LIVE")
        with self._lock, ch._lock:
            if not ch._live:
                other = self._handles.get(ch.name)
                if other is not None and other is not ch:
                    raise RuntimeError(
                        f"channel {ch.name!r} is already live on this layer "
                        f"as another object; get channels from "
                        f"layer.channel(name), never by constructing Channel"
                    )
                if len(self._channels) >= limit:
                    raise ChannelLimitError(
                        f"this channel layer holds {len(self._channels)} "
                        f"live channels ({CHANNELS_LIMIT_SETTING}={limit}); "
                        f"refusing to make channel {ch.name!r} live"
                    )
                # The backend's bookkeeping first: a backend that refuses the
                # channel (a LISTEN that cannot be registered) leaves it not
                # live and registers nothing.
                self._on_attached(ch)
                self._channels[ch.name] = ch
                if other is None:
                    self._handles[ch.name] = ch
                ch._live = True
            return register_locked()

    def _detach_if_idle(self, ch: Channel) -> None:
        """Remove ``ch`` from the live set if it is still idle.

        Called after an unsubscribe or leave found it idle under its own lock;
        a subscribe or join may have made it busy again since, so the removal
        re-reads it with both locks held and lets it go only if it is still
        live, unretained, and empty. Its history goes with it.
        """
        with self._lock, ch._lock:
            if not ch._idle_locked():
                return
            self._remove_locked(ch)

    def _remove_locked(self, ch: Channel) -> None:
        """Take ``ch`` out of the live set. Holds the layer's and ``ch``'s locks."""
        if self._channels.get(ch.name) is ch:
            del self._channels[ch.name]
        ch._live = False
        ch._history.clear()
        self._on_detached(ch)

    def _on_attached(self, ch: Channel) -> None:
        """A channel is becoming live. Holds both locks; for a backend's bookkeeping.

        Runs before the channel is registered: raising refuses it.
        """

    def _on_detached(self, ch: Channel) -> None:
        """A channel stopped being live. Holds both locks; for a backend."""

    def group(self, name: str) -> ChannelGroup:
        """Get the group named ``name``, creating it if no object for it lives.

        A group is held by the layer while it has a member (see
        :class:`ChannelGroup`); every caller asking for a name while one
        object for it lives gets that object.
        """
        with self._lock:
            grp = self._group_handles.get(name)
            if grp is None:
                grp = ChannelGroup(name=name, layer=self)
                self._group_handles[name] = grp
            return grp

    def _attach_group[T](
        self, grp: ChannelGroup, register_locked: Callable[[], T]
    ) -> T:
        """Make ``grp`` live and run ``register_locked`` in the same step.

        The group counterpart of :meth:`_attach`: ``register_locked`` runs
        with the layer's and the group's locks held, after ``grp`` is live, so
        the member it adds cannot be raced by a removal.

        Raises:
            ChannelLimitError: ``grp`` was not live and the layer already
                holds ``CHANNELS_MAX_LIVE`` live groups.
        """
        limit = get_setting("CHANNELS_MAX_LIVE")
        with self._lock, grp._lock:
            if not grp._live:
                other = self._group_handles.get(grp.name)
                if other is not None and other is not grp:
                    raise RuntimeError(
                        f"group {grp.name!r} is already live on this layer as "
                        f"another object; get groups from layer.group(name), "
                        f"never by constructing ChannelGroup"
                    )
                if len(self._groups) >= limit:
                    raise ChannelLimitError(
                        f"this channel layer holds {len(self._groups)} live "
                        f"groups ({CHANNELS_LIMIT_SETTING}={limit}); refusing "
                        f"to make group {grp.name!r} live"
                    )
                self._groups[grp.name] = grp
                if other is None:
                    self._group_handles[grp.name] = grp
                grp._live = True
            return register_locked()

    def _detach_group_if_idle(self, grp: ChannelGroup) -> None:
        """Remove ``grp`` from the live groups if it still has no member."""
        with self._lock, grp._lock:
            if not grp._live or grp._members:
                return
            if self._groups.get(grp.name) is grp:
                del self._groups[grp.name]
            grp._live = False

    def remove_channel(self, name: str) -> bool:
        """Remove a live channel now, with its subscribers, presence and history.

        Returns True if a channel of that name was live. Its subscribers stop
        receiving, and each one's ``on_removed`` is called once the locks are
        released — a :class:`ChannelBridge` subscribed to it closes, so its
        consumer's ``get()`` returns None rather than waiting forever. A
        handle to the channel still works and becomes live again on the next
        subscribe or join.

        Every subscriber is told even when one's ``on_removed`` raises; what
        they raised is raised afterwards as one ``ExceptionGroup``.
        """
        with self._lock:
            ch = self._channels.get(name)
            if ch is None:
                return False
            with ch._lock:
                removed = ch._subscriber_snapshot
                ch._subscribers.clear()
                ch._subscriber_snapshot = ()
                ch._presence.clear()
                ch._presence_refs.clear()
                ch.retain = False
                self._remove_locked(ch)
        if removed:
            _channels_subscribers.dec(len(removed))
        failures: list[Exception] = []
        for sub in removed:
            if sub.on_removed is None:
                continue
            try:
                sub.on_removed()
            # blind-except: collected, not swallowed -- every other subscriber is still told, and all failures are re-raised below as one ExceptionGroup.
            except Exception as exc:
                failures.append(exc)
        if failures:
            raise ExceptionGroup(
                f"on_removed callbacks failed while removing channel {name!r}",
                failures,
            )
        return True

    def remove_group(self, name: str) -> bool:
        """Remove a live group now, with its members. Returns True if found.

        A handle to it still works and becomes live again on the next ``add``.
        """
        with self._lock:
            grp = self._groups.get(name)
            if grp is None:
                return False
            with grp._lock:
                grp._members.clear()
                grp._live = False
                del self._groups[name]
        return True

    def channel_names(self) -> list[str]:
        """List the live channels' names."""
        with self._lock:
            return list(self._channels.keys())

    def group_names(self) -> list[str]:
        """List the live groups' names (the groups with a member)."""
        with self._lock:
            return list(self._groups.keys())

    def stats(self) -> dict[str, int]:
        """Get aggregate stats across all channels."""
        with self._lock:
            channels = list(self._channels.values())
            num_groups = len(self._groups)
        total_subs = 0
        total_presence = 0
        total_history = 0
        for ch in channels:
            s = ch.stats()
            total_subs += s["subscribers"]
            total_presence += s["presence"]
            total_history += s["history_size"]
        return {
            "channels": len(channels),
            "groups": num_groups,
            "total_subscribers": total_subs,
            "total_presence": total_presence,
            "total_history": total_history,
        }

    async def _propagate(self, msg: Message):
        """Propagate a message through the layer backend.

        Override in subclasses for cross-process delivery.
        InMemoryChannelLayer is no-op (already delivered locally).
        """
        pass

    async def connect(self):
        """Connect the layer backend (if needed)."""
        pass

    async def disconnect(self):
        """Disconnect the layer backend."""
        pass

    def is_listening(self) -> bool:
        """Whether a message published now would reach this process. A
        layer with no backend delivers within the process, always."""
        return True

    def install(self, app: HyperApp) -> None:
        """Make this ``app``'s channel layer, by the platform's one rule:
        connected and set as the process's layer when ``app`` starts
        (:func:`set_channel_layer`), disconnected and cleared when it stops,
        and reported on its readiness route as :data:`CHANNEL_LAYER_READINESS`
        (``channel_layer``) through :meth:`is_listening` -- for a
        :class:`PgChannelLayer`, whether its LISTEN is live, so a replica that
        lost its listener reads as not ready. An application never spells the
        check."""

        async def start() -> None:
            await self.connect()
            set_channel_layer(self)

        async def stop() -> None:
            if _channel_layer is self:
                set_channel_layer(None)
            await self.disconnect()

        app.on_startup(start)
        app.on_shutdown(stop)
        app.add_health_check(CHANNEL_LAYER_READINESS, self.is_listening)


# ---------------------------------------------------------------------------
# InMemory Channel Layer
# ---------------------------------------------------------------------------


@dataclass
class InMemoryChannelLayer(ChannelLayer):
    """In-process channel layer. Thread-safe. Zero-latency.

    Messages are delivered directly to local subscribers.
    No cross-process support — use PgChannelLayer for that.
    """

    pass  # All functionality is in ChannelLayer base


# ---------------------------------------------------------------------------
# PostgreSQL LISTEN/NOTIFY Channel Layer
# ---------------------------------------------------------------------------


#: PostgreSQL refuses a NOTIFY payload of 8000 bytes or more. A published
#: message whose envelope would reach it is staged in ``hyper_channel_messages``
#: and the NOTIFY carries the row's id instead.
_NOTIFY_PAYLOAD_MAX_BYTES = 7999


@dataclass(frozen=True, slots=True, init=False)
class _Envelope:
    """One NOTIFY for a PgChannelLayer channel, decoded.

    ``origin`` is the publishing layer's id (a layer drops its own echo),
    ``channel`` the channel name the message was published on, and exactly
    one of ``message`` (the message itself) and ``ref`` (the staging row a
    large message was put in) is set. One is built per inbound NOTIFY; the
    constructor is written for the reason Message's is.
    """

    origin: str
    channel: str
    message: Message | None
    ref: int | None

    def __init__(
        self, origin: str, channel: str, message: Message | None, ref: int | None
    ) -> None:
        object_setattr(self, "origin", origin)
        object_setattr(self, "channel", channel)
        object_setattr(self, "message", message)
        object_setattr(self, "ref", ref)


def _message_from_obj(obj: dict[str, JSONValue]) -> Message:
    """Build a Message from its decoded JSON object (:meth:`Message.frame`
    or the NOTIFY body). A timestamp that is absent or does not parse is
    refused, never read as now."""
    return Message(
        channel=obj["channel"],
        data=obj["data"],
        timestamp=parse_datetime(obj["timestamp"]),
        sender=obj.get("sender"),
    )


def _unwrap_payload(payload: str | bytes) -> _Envelope:
    """Decode a NOTIFY payload from a PgChannelLayer bus.

    The payload is ``{"_o": <origin>, "_c": <channel>, "_p": <message>}``, or
    ``{"_o", "_c", "_r": <staging row id>}`` for a message too large to
    inline. Anything else is not a deliverable frame and raises, so the
    caller logs the drop; there is no un-enveloped form.
    """
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8")
    obj = fast_json_loads(payload)
    if not isinstance(obj, dict):
        raise ValueError("PgChannelLayer: NOTIFY payload is not an envelope object")
    origin = obj.get("_o")
    channel = obj.get("_c")
    if not isinstance(origin, str) or not isinstance(channel, str):
        raise ValueError("PgChannelLayer: NOTIFY payload missing origin or channel")
    inner = obj.get("_p")
    if isinstance(inner, dict):
        message = _message_from_obj(inner)
        if message.channel != channel:
            raise ValueError(
                "PgChannelLayer: NOTIFY envelope channel does not match its message"
            )
        return _Envelope(origin=origin, channel=channel, message=message, ref=None)
    ref = obj.get("_r")
    if type(ref) is int:
        return _Envelope(origin=origin, channel=channel, message=None, ref=ref)
    raise ValueError("PgChannelLayer: NOTIFY payload carries neither message nor ref")


#: How many hex digits of SHA-256 name a channel on the wire: 128 bits, so two
#: names a client chose meet on one PostgreSQL channel only by a collision no
#: client can search for — and a collision costs a node one decode, since the
#: envelope names the channel and delivery is by that name.
_WIRE_DIGEST_HEX = 32

#: How much of ``pg_channel`` prefixes a wire name, for a reader of
#: ``pg_stat_activity``: prefix, ``_``, digest stay within PostgreSQL's 63.
_WIRE_PREFIX_MAX = 63 - 1 - _WIRE_DIGEST_HEX


def wire_channel_name(pg_channel: str, name: str, schema: str = "") -> str:
    """The PostgreSQL channel a ``PgChannelLayer`` channel is LISTENed and NOTIFYed on.

    ``<pg_channel prefix>_<32 hex digits>``, the digits being SHA-256 over
    ``pg_channel``, a NUL and the channel name (and, for a layer whose
    connection names a schema, a NUL and the schema between them). A channel
    name is anything a client sends — any length, any characters — and
    PostgreSQL keeps 63 bytes of an identifier, so the name never becomes one:
    the digest does. The prefix and the digest both carry ``pg_channel``, so
    layers on different buses never share a wire channel; the digest carries
    the schema, because NOTIFY channels belong to the DATABASE: two
    applications in two schemas of one database name their channels alike
    (``pager.live.1`` is organization 1 in each), and without it each would
    hear the other's.
    """
    keyed = f"{pg_channel}\0{schema}\0{name}" if schema else f"{pg_channel}\0{name}"
    digest = sha256_hex_truncated(
        keyed.encode("utf-8", "surrogatepass"), _WIRE_DIGEST_HEX
    )
    return f"{pg_channel[:_WIRE_PREFIX_MAX]}_{digest}"


class ChannelMessage(TimestampMixin, Model):
    """A published message too large for a NOTIFY payload, staged for readers.

    This class is the only description of ``hyper_channel_messages``; ``hyper
    setup`` and :class:`PgChannelLayer` both create it from here. UNLOGGED: a
    row lives for ``staging_message_ttl_seconds`` so every listening node can
    read it, and a crash that empties the table loses in-flight wake-ups the
    layer already treats as lossy. The index is the TTL reaper's sweep.
    """

    class Meta:
        table = "hyper_channel_messages"
        unlogged = True
        indexes = [Index(fields=("created_at",), name="idx_channel_messages_created")]

    id: int = Field(primary_key=True, auto=True)
    payload: str = Field()


@dataclass
class PgChannelLayer(ChannelLayer):
    """Cross-process channel layer using PostgreSQL LISTEN/NOTIFY.

    Messages published on one process are delivered to subscribers on
    all processes connected to the same PostgreSQL database.

    Architecture:
    - PUBLISH: ``SELECT pg_notify($1, $2)`` with bound parameters (injection-safe,
      escaping-free) on a pooled connection.
    - ONE PostgreSQL channel per layer channel, :func:`wire_channel_name` —
      ``pg_channel``'s prefix and a digest of the name, never the name itself,
      which is the client's and can be any length. A connected layer LISTENs on
      it while the channel is live here and UNLISTENs when the channel is
      removed, on the single multiplexed listener connection per database the
      native layer keeps. PostgreSQL delivers a session only the channels it
      LISTENs on, so a node is sent only the channels it has subscribers or
      present users for, and its LISTEN list is bounded by
      ``CHANNELS_MAX_LIVE``. Layers in one process on the same database and
      bus share the LISTEN (the first holder issues it, the last UNLISTENs).
      The listener self-heals: on a dropped connection it reconnects and
      re-LISTENs every channel still wanted.
    - Every NOTIFY carries an envelope naming the channel it was published on,
      and delivery is by that name: two names meeting on one wire channel
      would cost a decode, never a misdelivery.
    - Messages serialized as JSON in the NOTIFY payload.

    PostgreSQL NOTIFY payload limit is ~8000 bytes. For larger messages,
    the payload contains a reference to a row in an UNLOGGED staging table.

    DELIVERY CONTRACT — this is a LOSSY, WAKE-UP-ONLY signal, NOT a durable bus:
    - The per-subscriber bridge queue (``websocket_channel_handler``) is bounded and
      DROPS on overflow; a NOTIFY can also be lost on listener-connection blips. Treat a
      delivered message as "something changed, go read" — if you need every event, keep a
      durable ledger (an append-only table + a monotonic cursor) as the source of truth and
      use this layer only to wake readers. (MESH does exactly this with its realtime ledger.)
    - RECONNECT BLAST RADIUS: because one connection serves all channels, a listener
      reconnect momentarily affects EVERY channel at once (NOTIFYs during the gap are lost
      — inherent to LISTEN/NOTIFY, which has no cross-disconnect durability). The
      wake-up-only contract already covers this; durability-sensitive consumers must use a
      ledger as above.
    - CROSS-LOOP DELIVERY: a NOTIFY is dispatched on the layer's OWN delivery loop — a
      loop on a thread of its own, from ``connect()`` to ``disconnect()`` — and
      subscribers live on other event loops (a native worker's, the shared WebSocket
      loop pool). The bridge hops to each consumer's own loop via
      ``call_soon_threadsafe`` — subscriber callbacks must never touch another loop's
      objects directly. Not the loop ``connect()`` ran on: on the native server that is
      the startup hooks' loop, finished before the first request, and every message
      from another process was dropped ("no running event loop") — a dashboard saw only
      the moves made through its own replica.
    - EXACTLY-ONCE-PER-NODE locally: ``Channel.publish`` delivers to local subscribers
      synchronously AND fires a NOTIFY for OTHER processes. The publishing node's own
      multiplexed listener also receives that NOTIFY; an ``_origin_id`` stamped into the
      payload lets ``_receive`` DROP the echo so a local subscriber is never delivered the
      same publish twice (once inline + once via the NOTIFY round-trip). Several layers
      in one process on the same database and bus each receive every NOTIFY (the
      module's router hands it to each), and each drops only its own echo.

    Usage:
        layer = PgChannelLayer(database_url="postgres://localhost/mydb")
        await layer.connect()

        channel = layer.channel("events")
        channel.subscribe(my_callback)

        await channel.publish({"type": "update", "data": "hello"})

        await layer.disconnect()
    """

    database_url: str = ""
    # This layer's bus: it prefixes every wire channel name and is hashed into
    # it (see wire_channel_name), so two layers on one database with different
    # buses never hear each other. Lowercase ASCII letters, digits and
    # underscores, at most 63 bytes, not starting with a digit.
    pg_channel: str = "hyper_channels"
    # Rows in the large-message staging table are deleted only by the TTL
    # reaper, never on delivery (every listening node reads the same row).
    # These bound the UNLOGGED table: a row lives
    # ``staging_message_ttl_seconds``, and a publish reaps at most once per
    # ``staging_reap_interval_seconds``.
    staging_message_ttl_seconds: int = 300
    staging_reap_interval_seconds: float = 30.0
    # The search path ``database_url`` names ("" for the server default): it
    # is hashed into every wire channel name (wire_channel_name), so layers in
    # different schemas of one database never hear each other.
    _schema: str = field(default="", init=False, repr=False)
    _db: Database | None = field(default=None, init=False, repr=False)
    # The delivery loop (see CROSS-LOOP DELIVERY): set while connected.
    _loop: asyncio.AbstractEventLoop | None = field(
        default=None, init=False, repr=False
    )
    _loop_thread: threading.Thread | None = field(default=None, init=False, repr=False)
    # Whether this layer is connected to the listener: holding a hub
    # subscription for each live channel. Changed only under ``_lock``, which
    # is also held whenever a channel becomes live or stops being live, so
    # the subscriptions held are exactly the live channels' while it is set.
    _on_bus: bool = field(default=False, init=False, repr=False)
    _subscriptions: dict[str, listen_hub.Subscription] = field(
        default_factory=dict, init=False, repr=False
    )
    _staging_table_created: bool = field(default=False, init=False, repr=False)
    _last_staging_reap: float = field(default=0.0, init=False, repr=False)
    # Per-layer-instance id stamped into every NOTIFY payload so this node's own listener
    # can DROP the echo of a publish it already delivered to local subscribers inline.
    # uuid4 hex is unique per process/instance — two nodes never collide.
    _origin_id: str = field(
        default_factory=lambda: _uuid.uuid4().hex, init=False, repr=False
    )

    def __post_init__(self) -> None:
        name = self.pg_channel
        if not (
            0 < len(name) <= 63
            and name.isascii()
            and name.replace("_", "a").isalnum()
            and name == name.lower()
            and not ascii_digits(name[0])
        ):
            raise ValueError(
                f"PgChannelLayer pg_channel {name!r} must be 1-63 lowercase ASCII "
                f"letters, digits or underscores, not starting with a digit: the "
                f"LISTEN and the pg_notify() of any other name are different "
                f"channels"
            )
        self._schema = split_search_path(self.database_url).search_path

    def wire_channel(self, name: str) -> str:
        """The PostgreSQL channel this layer LISTENs and NOTIFYs channel
        ``name`` on (its bus, its schema, the name: :func:`wire_channel_name`)."""
        return wire_channel_name(self.pg_channel, name, self._schema)

    async def connect(self):
        """Connect to PostgreSQL for NOTIFY sends, and LISTEN on the live channels."""
        self._db = Database(self.database_url)
        await self._db.connect()
        self._start_delivery()
        self._start_listener()

    def _start_delivery(self) -> None:
        """Start the loop inbound messages are delivered on, on a thread of
        its own; it runs until :meth:`disconnect`. Returns once it runs, so a
        NOTIFY received from here on has somewhere to go."""
        if self._loop is not None:
            return
        loop = asyncio.new_event_loop()
        running = threading.Event()

        def serve() -> None:
            asyncio.set_event_loop(loop)
            loop.call_soon(running.set)
            try:
                loop.run_forever()
            finally:
                loop.close()

        thread = platform_thread(serve, name="pg-channel-delivery")
        thread.start()
        running.wait()
        self._loop, self._loop_thread = loop, thread

    def _stop_delivery(self) -> None:
        """Stop the delivery loop and wait for its thread (idempotent)."""
        loop, thread = self._loop, self._loop_thread
        self._loop, self._loop_thread = None, None
        if loop is None or thread is None:
            return
        loop.call_soon_threadsafe(loop.stop)
        thread.join()

    def is_listening(self) -> bool:
        """Whether a NOTIFY sent now would reach this process: the readiness
        question for cross-replica delivery.

        True when the layer holds its publish connection and every channel it
        wants is LISTENed on a live listener connection — or it wants none. A
        dropped LISTEN connection reads as not listening from the moment it is
        lost until the listener has reconnected and LISTENed every channel
        again (the native listener takes its channels off the wire when the
        connection goes, see :func:`hyperdjango.listen.listener_stats`), so the probe sees the
        silent failure a publish-handle check could not.
        """
        if self._db is None:
            return False
        with self._lock:
            wants = self._on_bus and bool(self._channels)
        if not wants:
            return True
        stats = listen_hub.listener_stats(self.database_url)
        return stats is not None and stats.listening

    async def disconnect(self):
        """Release this layer's LISTENs, stop receiving, and disconnect."""
        with self._lock:
            if self._on_bus:
                for subscription in self._subscriptions.values():
                    subscription.close()
                self._subscriptions.clear()
                self._on_bus = False
        if self._db is not None:
            await self._db.disconnect()
            self._db = None
        self._stop_delivery()
        self._staging_table_created = False

    def _start_listener(self) -> None:
        """LISTEN on every live channel, through the process's LISTEN hub
        (:mod:`hyperdjango.listen`: one listener connection per database, any
        number of receivers per channel). From here on a channel becoming
        live LISTENs and one removed UNLISTENs (:meth:`_on_attached`,
        :meth:`_on_detached`). A LISTEN that cannot be registered undoes the
        ones this call made and raises."""
        with self._lock:
            if self._on_bus:
                return
            try:
                for name in self._channels:
                    self._listen(name)
            except BaseException:
                for subscription in self._subscriptions.values():
                    subscription.close()
                self._subscriptions.clear()
                raise
            self._on_bus = True

    def _listen(self, name: str) -> None:
        """Subscribe this layer to channel ``name``'s wire channel."""
        if name in self._subscriptions:
            return
        self._subscriptions[name] = listen_hub.subscribe(
            self.database_url,
            self.wire_channel(name),
            self._receive_payload,
        )

    def _on_attached(self, ch: Channel) -> None:
        """LISTEN on a channel becoming live, when connected (raising refuses it)."""
        if self._on_bus:
            self._listen(ch.name)

    def _on_detached(self, ch: Channel) -> None:
        """UNLISTEN a channel that stopped being live, when connected."""
        if self._on_bus:
            subscription = self._subscriptions.pop(ch.name, None)
            if subscription is not None:
                subscription.close()

    def _receive_payload(self, payload: str) -> None:
        """The hub's receiver for this layer: decode one NOTIFY, deliver it.
        Runs on the native listener thread; an undecodable NOTIFY is logged
        loudly and dropped (the hub isolates a receiver that raises)."""
        try:
            envelope = _unwrap_payload(payload)
        # blind-except: callback thread — log message-loss loudly, stay alive.
        except Exception as e:
            logger.opt(exception=e).error(
                "PgChannelLayer: dropped inbound NOTIFY on bus {pg_channel} "
                "(payload could not be decoded).",
                pg_channel=self.pg_channel,
            )
            return
        self._receive(envelope)

    def _receive(self, envelope: _Envelope) -> None:
        """Deliver one decoded NOTIFY to this layer's live channel.

        Runs on the native listener thread. Our own publish's echo is dropped
        (it was delivered inline); a channel that is not live on this layer —
        another layer on the bus holds the LISTEN, or the NOTIFY was sent just
        before the UNLISTEN — has nobody to deliver to here, so the NOTIFY is
        dropped before any further work; a staged large message is read from
        the table on the layer's loop.
        """
        if envelope.origin == self._origin_id:
            return
        ch = self._channels.get(envelope.channel)
        if ch is None:
            return
        loop = self._loop
        if loop is None or not loop.is_running():
            # Only between a disconnect and the listener's last NOTIFY: a
            # connected layer's own delivery loop runs until disconnect().
            logger.warning(
                "PgChannelLayer: a NOTIFY on channel {channel} arrived after "
                "the layer disconnected; dropped.",
                channel=envelope.channel,
            )
            return
        if envelope.message is not None:
            asyncio.run_coroutine_threadsafe(ch._deliver(envelope.message), loop)
        else:
            asyncio.run_coroutine_threadsafe(self._deliver_ref(envelope.ref), loop)

    def _envelope(self, msg: Message, body: dict[str, JSONValue] | int) -> str:
        """The bus NOTIFY payload for ``msg``: the message, or its staging row."""
        env: dict[str, JSONValue] = {"_o": self._origin_id, "_c": msg.channel}
        if isinstance(body, int):
            env["_r"] = body
        else:
            env["_p"] = body
        encoded = fast_json_dumps(env)
        if isinstance(encoded, bytes):
            encoded = encoded.decode("utf-8")
        return encoded

    async def _propagate(self, msg: Message):
        """Send NOTIFY to PostgreSQL for cross-process delivery."""
        if self._db is None:
            logger.warning(
                "PgChannelLayer._propagate called but not connected. "
                "Call await layer.connect() first."
            )
            return

        body = msg.frame()
        wrapped = self._envelope(msg, body)
        # PostgreSQL's limit is on the payload's BYTES; a character count
        # passes a multi-byte payload that the server then refuses.
        if (
            len(wrapped) * 4 > _NOTIFY_PAYLOAD_MAX_BYTES
            and len(wrapped.encode("utf-8")) > _NOTIFY_PAYLOAD_MAX_BYTES
        ):
            row_id = await self._stage_large_message(msg.to_json())
            wrapped = self._envelope(msg, row_id)

        # Use the pg_notify(text, text) FUNCTION with bound parameters rather
        # than the NOTIFY command with a hand-escaped string literal: it is
        # injection-safe and, crucially, escaping-free — the previous
        # single-quote+backslash escaping corrupted every payload under
        # standard_conforming_strings=on (the default), where backslashes in a
        # '...' literal are literal, so doubling them reached the receiver as
        # invalid JSON and silently dropped the message.
        await self._db.execute(
            "SELECT pg_notify($1, $2)",
            self.wire_channel(msg.channel),
            wrapped,
        )

    async def _stage_large_message(self, payload: str) -> int:
        """Store a large message in the staging table and return its ID.

        The table is :class:`ChannelMessage`'s, provisioned from the model the
        way ``hyper setup`` provisions it (idempotent), the first time this
        layer stages a message.
        """
        if not self._staging_table_created:
            await provision_tables(self._db, [ChannelMessage])
            self._staging_table_created = True
        await self._reap_stale_staging_rows()
        staged = ChannelMessage(payload=payload)
        await staged.save(db=self._db)
        return staged.id

    async def _reap_stale_staging_rows(self) -> None:
        """Delete staged large-message rows older than the TTL.

        This is the SOLE deleter of staging rows. `_deliver_ref` deliberately
        does not delete on receipt: in a multi-node deployment the same row must
        be read independently by every listening node, so a delivery-time delete
        would race and starve other nodes' subscribers. Time-based reaping gives
        all nodes a bounded window (``staging_message_ttl_seconds``) to read the
        payload, then GCs it. The staging table is shared, so whichever node
        publishes runs this and cleans rows for the whole cluster. Runs at most
        once per ``staging_reap_interval_seconds`` (monotonic-clocked, so no
        delete storm on a publish burst).
        """
        now = time.monotonic()
        if now - self._last_staging_reap < self.staging_reap_interval_seconds:
            return
        self._last_staging_reap = now
        # ``created_at`` is stamped by the model's save on the publishing
        # node's clock, and the cutoff is read from the same kind of clock.
        cutoff = utc_now() - timedelta(seconds=self.staging_message_ttl_seconds)
        with contextlib.suppress(Exception):
            await (
                ChannelMessage.objects.using(self._db)
                .filter(created_at__lt=cutoff)
                .delete()
            )

    async def _deliver_ref(self, row_id: int) -> None:
        """Resolve a large message from the staging table and deliver it locally.

        Runs on the layer's event loop (scheduled from the listener thread's
        ``_receive``) on every node that received the staging-row NOTIFY EXCEPT the
        publisher (which already delivered inline and drops its own echo). A
        missing row (already TTL-reaped) is a no-op.

        This path does NOT delete the row. In a multi-node deployment — the
        reason PgChannelLayer exists — the SAME row_id is broadcast to every
        listening node, and each must independently SELECT the payload to deliver
        to ITS local subscribers. If any one node deleted the row on delivery,
        it would race the others and starve their subscribers of the message
        (with 3+ nodes, all but the delete-winner miss it). Cleanup is therefore
        purely time-based: ``_reap_stale_staging_rows`` (TTL) is the sole
        deleter, giving every node a bounded window to read the payload. The
        staging table is shared, so the publishing node's reaper GCs rows for the
        whole cluster — a subscribe-only node need not (and does not) delete.
        """
        try:
            staged = (
                await ChannelMessage.objects.using(self._db).filter(id=row_id).first()
            )
            if staged is None:
                return
            msg = Message.from_json(staged.payload)
            ch = self._channels.get(msg.channel)
            if ch is not None:
                await ch._deliver(msg)
        # Staged large-message resolution — any failure is logged loudly; the row
        # stays (TTL reaper owns deletion) so a transient parse/delivery failure
        # is retryable, not a silent loss, and there is no caller to re-raise to.
        # blind-except: keep the listener alive; never lose a staged message.
        except Exception as e:
            logger.opt(exception=e).error(
                "PgChannelLayer: failed to resolve/deliver staged large message "
                "(row {row_id}); leaving staging row for TTL reaper.",
                row_id=row_id,
            )


# ---------------------------------------------------------------------------
# Channel → consumer bridge
# ---------------------------------------------------------------------------


class Overflow(StrEnum):
    """What a :class:`ChannelBridge` does with a message it has no room for."""

    #: Drop the oldest queued message to make room: a live view that wants
    #: the latest state (a dashboard, a presence list).
    DROP_OLDEST = "drop_oldest"
    #: Drop the arriving message: what is queued is delivered, what did not
    #: fit is not.
    DROP_NEWEST = "drop_newest"
    #: The consumer fell behind: the bridge closes and delivers nothing
    #: more, so a consumer that must never miss a message (a ledger, a feed
    #: with sequence numbers) reconnects and resynchronises instead of
    #: reading past a hole.
    CLOSE = "close"
    #: The newest message supersedes the oldest queued one, which is not
    #: counted as dropped: the consumer needs only the latest (a wake-up
    #: hint whose receiver pulls the real data itself, a latest-state
    #: snapshot). With ``max_queue=1`` every burst coalesces into one message.
    SUPERSEDE = "supersede"


class PumpEnd(StrEnum):
    """Why :func:`ws_pump` returned."""

    #: The client closed the socket (or it dropped).
    CLIENT_CLOSED = "client_closed"
    #: A send to the client failed: the peer is gone or was shed.
    SEND_FAILED = "send_failed"
    #: The bridge overflowed under ``Overflow.CLOSE``; the socket was closed
    #: with 1013 ("try again later").
    FELL_BEHIND = "fell_behind"
    #: The server closed the bridge; the socket was closed with 1000.
    BRIDGE_CLOSED = "bridge_closed"
    #: The client sent a frame that is not JSON; the socket was closed with
    #: 1007 ("invalid frame payload data").
    BAD_FRAME = "bad_frame"


_bridge_dropped = _tel_metrics.CounterVec(
    "hyperdjango_channels_bridge_dropped_total",
    "Channel messages a ChannelBridge had no room for, by overflow policy",
    ["policy"],
)


@dataclass(init=False)
class ChannelBridge:
    """Deliver channel and live-query messages to one async consumer.

    Subscriber callbacks run on whichever thread published — another
    connection's event loop, a worker thread, the PostgreSQL listener's
    loop — and an ``asyncio`` object belongs to one loop. The bridge is the
    one crossing: :meth:`deliver` is a plain callback any thread may call, it
    hands the message to the consumer's loop (``call_soon_threadsafe``, or
    directly when already on it), and the consumer awaits :meth:`get` there.
    Nothing parks a thread: a thousand open sockets are a thousand queues on
    their loops, not a thousand threads blocked in ``Queue.get``.

    Messages from one publishing thread arrive in the order it published
    them. The queue holds at most ``max_queue`` messages; a message past that
    is handled by ``overflow`` and counted in
    ``hyperdjango_channels_bridge_dropped_total{policy}``.

    Build it inside the consuming coroutine (it binds that coroutine's
    running loop) and hold it with ``async with`` — leaving the block
    unsubscribes every channel it subscribed, however the block ends::

        async with ChannelBridge(max_queue=500) as bridge:
            bridge.subscribe(layer.channel(f"room:{room_id}"))
            with live.connection() as conn:
                conn.watch("ChatMessage", bridge.deliver, filters={"room_id": 5})
                await ws_pump(ws, bridge, handlers={"message": on_chat})
    """

    max_queue: int
    overflow: Overflow
    #: How many messages this bridge had no room for.
    dropped: int
    _loop: asyncio.AbstractEventLoop
    _loop_thread: int
    _pending: deque[Message]
    _waiter: asyncio.Future[None] | None
    _closed: bool
    _fell_behind: bool
    _subscriptions: list[tuple[Channel, int]]
    _resume_position: Callable[[Message], int] | None
    _resume_through: int

    def __init__(
        self, *, max_queue: int = 1000, overflow: Overflow = Overflow.DROP_OLDEST
    ) -> None:
        if max_queue < 1:
            raise ValueError(
                f"ChannelBridge(max_queue={max_queue}): the queue holds at "
                "least one message"
            )
        # Raises RuntimeError outside a coroutine: a bridge delivers to the
        # loop that built it, and there is none to deliver to here.
        self._loop = asyncio.get_running_loop()
        self._loop_thread = threading.get_ident()
        self.max_queue = max_queue
        self.overflow = overflow
        self.dropped = 0
        self._pending = deque()
        self._waiter = None
        self._closed = False
        self._fell_behind = False
        self._subscriptions = []
        self._resume_position = None
        self._resume_through = 0

    @property
    def closed(self) -> bool:
        """Whether the bridge delivers nothing more."""
        return self._closed

    @property
    def fell_behind(self) -> bool:
        """Whether the bridge closed because ``Overflow.CLOSE`` overflowed."""
        return self._fell_behind

    def subscription_count(self) -> int:
        """How many channel subscriptions the bridge holds."""
        return len(self._subscriptions)

    def subscribe(
        self,
        channel: Channel,
        *,
        filter_fn: Callable[[Message], bool] | None = None,
        user_id: str | None = None,
        history: int = 0,
    ) -> list[Message]:
        """Deliver ``channel``'s messages through this bridge.

        With ``history`` > 0 the channel's last ``history`` messages are
        returned, snapshotted in the same lock acquisition that registers the
        subscription, so each message is either in the returned list or
        delivered through the bridge — never both, never neither
        (``Channel.subscribe_with_history``). The subscription is removed when
        the bridge closes, and the bridge closes when the layer removes the
        channel (``ChannelLayer.remove_channel``): its consumer's :meth:`get`
        returns None instead of waiting for messages that will never come.

        Raises:
            PermissionError: the channel's ``auth_fn`` refused ``user_id``.
            ChannelLimitError: the layer holds ``CHANNELS_MAX_LIVE`` channels.
            RuntimeError: the bridge is closed.
        """
        if self._closed:
            raise RuntimeError(
                f"ChannelBridge is closed; refusing a subscription to {channel.name!r}"
            )
        if history > 0:
            sub_id, backlog = channel.subscribe_with_history(
                self.deliver,
                filter_fn=filter_fn,
                user_id=user_id,
                history_limit=history,
                on_removed=self._channel_removed,
            )
        else:
            sub_id = channel.subscribe(
                self.deliver,
                filter_fn=filter_fn,
                user_id=user_id,
                on_removed=self._channel_removed,
            )
            backlog = []
        self._subscriptions.append((channel, sub_id))
        return backlog

    def deliver(self, msg: Message) -> None:
        """Queue ``msg`` for the consumer. Any thread; never blocks, never raises.

        The subscriber callback for channels and live queries alike.
        """
        if self._closed:
            return
        if threading.get_ident() == self._loop_thread:
            self._offer(msg)
            return
        # A closed loop means the consumer is gone; there is nobody to queue for.
        with contextlib.suppress(RuntimeError):
            self._loop.call_soon_threadsafe(self._offer, msg)

    def _offer(self, msg: Message) -> None:
        """Queue ``msg``. Runs on the consumer's loop thread only."""
        if self._closed:
            return
        pending = self._pending
        if len(pending) >= self.max_queue:
            policy = self.overflow
            if policy is Overflow.SUPERSEDE:
                pending.popleft()
                pending.append(msg)
                self._wake()
                return
            self.dropped += 1
            _bridge_dropped.inc_tuple((policy.value,))
            if policy is Overflow.DROP_NEWEST:
                return
            if policy is Overflow.CLOSE:
                self._fell_behind = True
                self._closed = True
                pending.clear()
                self._wake()
                return
            pending.popleft()
        pending.append(msg)
        self._wake()

    def _channel_removed(self) -> None:
        """The layer removed a channel this bridge subscribes to: close the
        bridge on its consumer's loop. Any thread; never raises."""
        if threading.get_ident() == self._loop_thread:
            self.close()
            return
        # A closed loop means the consumer is gone; there is nobody to tell.
        with contextlib.suppress(RuntimeError):
            self._loop.call_soon_threadsafe(self.close)

    def _wake(self) -> None:
        waiter = self._waiter
        if waiter is not None and not waiter.done():
            waiter.set_result(None)

    def resume_after(self, position: Callable[[Message], int], through: int) -> None:
        """Deliver only messages positioned after ``through``.

        For a consumer that replays a snapshot before going live: it
        subscribes FIRST (so nothing published while it snapshots is lost),
        then snapshots up to ``through`` and sends that replay itself. A
        message published in between is in the replay and in the bridge;
        from this call on :meth:`get` skips every message whose
        ``position(msg)`` — its sequence number — is at or below ``through``,
        whether already queued or still to arrive. A skipped message is not
        counted as dropped: the replay delivered it. Call it on the
        consumer's loop.
        """
        self._resume_position = position
        self._resume_through = through

    async def get(self) -> Message | None:
        """The next message, waiting for one; None once the bridge is closed."""
        while True:
            if self._closed:
                return None
            if self._pending:
                msg = self._pending.popleft()
                position = self._resume_position
                if position is not None and position(msg) <= self._resume_through:
                    continue
                return msg
            waiter = self._loop.create_future()
            self._waiter = waiter
            try:
                await waiter
            finally:
                self._waiter = None

    def close(self) -> None:
        """Unsubscribe everything and stop delivering. Idempotent.

        A consumer waiting in :meth:`get` wakes with None.
        """
        self._closed = True
        subscriptions, self._subscriptions = self._subscriptions, []
        for channel, sub_id in subscriptions:
            channel.unsubscribe(sub_id)
        self._pending.clear()
        if threading.get_ident() == self._loop_thread:
            self._wake()
        else:
            with contextlib.suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._wake)

    def __aiter__(self) -> ChannelBridge:
        """Iterate the bridged messages until the bridge closes.

        The shape a Server-Sent Events stream consumes::

            async def stream():
                async with ChannelBridge(max_queue=64) as bridge:
                    bridge.subscribe(changes)
                    yield {"event": "snapshot", "data": snapshot()}
                    async for msg in bridge:
                        yield msg.data

            return Response.sse(stream())

        When the client goes away the server closes the generator, which
        leaves the ``async with`` and unsubscribes.
        """
        return self

    async def __anext__(self) -> Message:
        msg = await self.get()
        if msg is None:
            raise StopAsyncIteration
        return msg

    async def __aenter__(self) -> ChannelBridge:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self.close()


#: What a client frame handler is: called with the decoded JSON object.
type FrameHandler = Callable[[dict[str, JSONValue]], Awaitable[None]]

#: The frame answering a client frame that is not a JSON object with a
#: string ``type``.
_NOT_A_TYPED_FRAME: frozendict[str, JSONValue] = frozendict(
    error_frame('a frame is a JSON object with a string "type"')
)
_PONG: frozendict[str, JSONValue] = frozendict(ws_frame("pong"))


async def ws_pump(
    ws: ZigWebSocket | WebSocket,
    bridge: ChannelBridge,
    *,
    handlers: Mapping[str, FrameHandler] | None = None,
    encode: Callable[[Message], JSONValue] | None = None,
    answer_ping: bool = True,
) -> PumpEnd:
    """Pump ``bridge`` into ``ws`` and ``ws``'s frames into ``handlers``.

    Two cooperative tasks on the socket's loop, no thread: the writer sends
    each bridged message (its ``data``, or ``encode(msg)``) as a JSON frame,
    awaiting the socket's drain so a slow client pushes back on the bridge's
    bounded queue; the reader decodes each client frame as a JSON object and
    awaits ``handlers[frame["type"]](frame)``. ``{"type": "ping"}`` is
    answered ``{"type": "pong"}`` when ``answer_ping``; a frame that is not
    an object with a string ``type``, or whose type has no handler, is
    answered with an ``{"type": "error", "detail": ...}`` frame; a frame that
    is not JSON closes the socket (1007).

    Whichever side ends first ends both: the other task is cancelled, the
    bridge is closed (so every channel subscription goes with the socket),
    and the socket is closed with the code the end calls for (1013 when the
    bridge fell behind, 1000 when the server closed the bridge, 1007 for a
    frame that is not JSON). A handler that raises ends the pump the same
    way and the exception propagates to the caller.
    """
    table: Mapping[str, FrameHandler] = handlers if handlers is not None else {}
    for kind, handler in table.items():
        require_async_callable(handler, owner="ws_pump", param=f"handlers[{kind!r}]")

    async def _write() -> PumpEnd:
        while True:
            msg = await bridge.get()
            if msg is None:
                if bridge.fell_behind:
                    return PumpEnd.FELL_BEHIND
                return PumpEnd.BRIDGE_CLOSED
            try:
                await ws.send_json(msg.data if encode is None else encode(msg))
            except WebSocketDisconnect, OSError:
                return PumpEnd.SEND_FAILED

    async def _read() -> PumpEnd:
        try:
            while True:
                raw = await ws.receive_text()
                try:
                    frame = fast_json_loads(raw)
                except ValueError:
                    return PumpEnd.BAD_FRAME
                if not isinstance(frame, dict) or not isinstance(
                    frame.get("type"), str
                ):
                    await ws.send_json(_NOT_A_TYPED_FRAME)
                    continue
                kind = frame["type"]
                if answer_ping and kind == "ping":
                    await ws.send_json(_PONG)
                    continue
                handler = table.get(kind)
                if handler is None:
                    await ws.send_json(error_frame(f"unknown frame type {kind!r}"))
                    continue
                await handler(frame)
        except WebSocketDisconnect, OSError:
            return PumpEnd.CLIENT_CLOSED
        except UnicodeDecodeError:
            # A binary frame whose bytes are not UTF-8 is not a JSON frame.
            return PumpEnd.BAD_FRAME

    reader = asyncio.create_task(_read())
    writer = asyncio.create_task(_write())
    try:
        done, _ = await asyncio.wait(
            (reader, writer), return_when=asyncio.FIRST_COMPLETED
        )
    finally:
        for task in (reader, writer):
            if not task.done():
                task.cancel()
        await asyncio.gather(reader, writer, return_exceptions=True)
        bridge.close()
    first = reader if reader in done else writer
    end = first.result()  # a handler's exception propagates from here
    if end is PumpEnd.FELL_BEHIND:
        await ws.close(1013, "fell behind")
    elif end is PumpEnd.BRIDGE_CLOSED:
        await ws.close(1000, "")
    elif end is PumpEnd.BAD_FRAME:
        await ws.close(1007, "frame is not JSON")
    return end


# ---------------------------------------------------------------------------
# WebSocket channel helper
# ---------------------------------------------------------------------------


async def websocket_channel_handler(
    ws,
    channel: Channel,
    user_id: str | None = None,
    on_message: Callable | None = None,
    on_connect: Callable | None = None,
    on_disconnect: Callable | None = None,
    queue_size: int = 1000,
):
    """Standard WebSocket-to-channel bridge.

    Subscribes the WebSocket to a channel, forwards messages bidirectionally,
    manages presence, and handles clean disconnect.

    Usage:
        @app.websocket("/ws/chat/{room}")
        async def chat(ws):
            await ws.accept()
            channel = layer.channel(f"chat:{ws.path_params['room']}")
            await websocket_channel_handler(ws, channel, user_id="user42")

    Message flow:
        Client → WebSocket → on_message callback → channel.publish()
        Channel → subscriber callback → WebSocket.send_text()

    When the layer removes the channel (``ChannelLayer.remove_channel``) the
    WebSocket is closed with 1001 (going away) and reason
    :data:`CHANNEL_REMOVED_REASON`; the usual cleanup and ``on_disconnect``
    still run.
    """
    # Bounded queue for messages from channel → WebSocket (backpressure).
    # The subscriber callback fires SYNCHRONOUSLY on the *publisher's* thread
    # (see Channel._deliver_to) — which is another connection's loop/worker
    # thread, not this connection's. asyncio.Queue is NOT thread-safe, so we
    # must hop onto this connection's loop with call_soon_threadsafe rather
    # than touch the queue directly from the callback. This is required for
    # correctness under every server model (it was racy before this fix even
    # in the thread-per-connection model), and it is cooperative — it never
    # parks a thread per connection.
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[Message] = asyncio.Queue(maxsize=queue_size)

    def _enqueue(msg: Message):
        try:
            queue.put_nowait(msg)
        except asyncio.QueueFull:
            logger.debug(
                "WebSocket queue full for channel {name}, dropping message",
                name=channel.name,
            )
        except asyncio.QueueShutDown:
            # The channel was removed and this connection is closing: a
            # delivery scheduled before the removal has nowhere to go.
            pass

    def forward_to_ws(msg: Message):
        """Channel subscriber callback (runs on the publisher's thread)."""
        with contextlib.suppress(RuntimeError):  # loop closing/closed
            loop.call_soon_threadsafe(_enqueue, msg)

    # Resolved on this connection's loop when the layer removes the channel
    # (ChannelLayer.remove_channel → on_removed): the connection then closes
    # with 1001 rather than staying open on a channel that delivers nothing.
    removed: asyncio.Future[None] = loop.create_future()

    def _mark_removed() -> None:
        if not removed.done():
            removed.set_result(None)

    def channel_removed() -> None:
        """The subscription's on_removed (any thread)."""
        with contextlib.suppress(RuntimeError):  # loop closing/closed
            loop.call_soon_threadsafe(_mark_removed)

    # Everything from subscribe onward runs INSIDE the try so the finally always
    # unsubscribes — a client that disconnects during history replay or on_connect
    # (both of which await/send and can raise WebSocketDisconnect) must NOT escape
    # before cleanup, or its Subscription leaks in Channel._subscribers forever
    # (its queue keeps taking refs and every publish keeps doing a dead
    # call_soon_threadsafe). sub_id/joined start unset so the finally can tell
    # what actually happened before any failure.
    sub_id: int | None = None
    joined = False
    try:
        # Subscribe to channel AND snapshot history atomically. Doing this in one
        # lock acquisition prevents double delivery of a message published in the
        # subscribe→replay window (it would otherwise be both queued to us and
        # present in the replayed history). See Channel.subscribe_with_history.
        sub_id, history_snapshot = channel.subscribe_with_history(
            forward_to_ws, user_id=user_id, on_removed=channel_removed
        )

        # Join presence
        if user_id:
            channel.join(user_id)
            joined = True

        # Replay the history snapshot taken atomically at subscribe time.
        for msg in history_snapshot:
            await ws.send_json(msg.frame())

        # Notify connect
        if on_connect:
            if inspect.iscoroutinefunction(on_connect):
                await on_connect(ws, channel)
            else:
                on_connect(ws, channel)

        async def ws_to_channel():
            """Read from WebSocket, publish to channel. Always ends the queue on exit."""
            try:
                async for text in ws.iter_text():
                    if on_message:
                        if inspect.iscoroutinefunction(on_message):
                            await on_message(text, channel, ws)
                        else:
                            on_message(text, channel, ws)
                    else:
                        try:
                            data = fast_json_loads(text)
                        except ValueError, TypeError:
                            data = {"text": text}
                        await channel.publish(data, sender=user_id)
            finally:
                # End of stream is the queue shutting down, never a put: a put
                # waits for room only the outbound pump makes, and that pump
                # may already have ended (a failed send) with the queue full.
                # Shutting down never waits; the outbound pump still sends
                # what is queued, then its get() raises QueueShutDown.
                queue.shutdown()

        # Fast path: if the WS backend accepts pre-encoded UTF-8 text bytes, the
        # whole fan-out is 1 encode (shared + cached on the Message) + N native
        # byte-sends — no per-subscriber decode/re-encode. The Message payload is
        # produced by our own JSON encoder, so it is valid UTF-8. Absent on the
        # ASGI WebSocket, where getattr returns None and we use send_text.
        # dynamic-attr: ws may be our native WebSocket (exposes the _send_text_bytes fast path) or an ASGI WebSocket (does not) — a genuine cross-backend capability probe
        send_text_bytes = getattr(ws, "_send_text_bytes", None)

        async def channel_to_ws():
            """Read from channel queue, send to WebSocket. Stops when the queue
            is shut down (end of stream, channel removal)."""
            while True:
                try:
                    msg = await queue.get()
                except asyncio.QueueShutDown:
                    break
                try:
                    if send_text_bytes is not None:
                        send_text_bytes(msg.to_json_bytes())
                    else:
                        await ws.send_text(msg.to_json())
                # Any send failure means the peer is gone or the transport is
                # broken; break the pump loop and let outer teardown/cleanup run.
                # blind-except: peer gone / dead transport ends the outbound pump.
                except Exception:
                    break

        pumps = asyncio.gather(ws_to_channel(), channel_to_ws())
        await asyncio.wait((pumps, removed), return_when=asyncio.FIRST_COMPLETED)
        if pumps.done():
            pumps.result()
        else:
            # The layer removed the channel: nothing will be delivered on it
            # again, so the client is told it went away. Shutting the queue
            # down (immediately: what is queued is dropped) ends the outbound
            # pump; the inbound pump ends the queue the same way, by shutting
            # it down, so no ending path ever waits on the queue.
            queue.shutdown(immediate=True)
            pumps.cancel()
            await asyncio.wait((pumps,))
            if not pumps.cancelled():
                pumps.exception()  # retrieved: the pumps' ending is this one
            await ws.close(GOING_AWAY_CLOSE_CODE, CHANNEL_REMOVED_REASON)
    except PermissionError:
        # Auth denial from channel.subscribe() is a control signal, not a
        # transport error — it must propagate so the caller can reject/close the
        # WebSocket. Swallowing it (below) would let a denied client "connect".
        raise
    # A mid-session disconnect (WebSocketDisconnect) or send failure is expected
    # end-of-connection; fall through to the finally cleanup. PermissionError
    # (auth denial) is caught above and re-raised so denied clients never connect.
    # blind-except: normal WebSocket teardown — disconnect falls to cleanup.
    except Exception:
        # A disconnect (WebSocketDisconnect) or send failure mid-session is
        # normal teardown — fall through to cleanup.
        pass
    finally:
        # on_disconnect pairs with a real subscription: fire it only if we
        # actually subscribed (sub_id set). A pre-subscribe failure (e.g. auth
        # denial) never "connected", so it must not emit a disconnect.
        if sub_id is not None:
            channel.unsubscribe(sub_id)
            if joined and user_id:
                channel.leave(user_id)

            if on_disconnect:
                if inspect.iscoroutinefunction(on_disconnect):
                    await on_disconnect(ws, channel)
                else:
                    on_disconnect(ws, channel)


# ---------------------------------------------------------------------------
# Global channel layer singleton
# ---------------------------------------------------------------------------

_channel_layer: ChannelLayer | None = None

# The classes a publish or a delivery builds or type-tests, on whichever thread
# runs it: a Message per publish, the subscriber records and the channel read
# per delivery, the layer whose methods every publish reaches, the envelope per
# inbound NOTIFY. Pinned with their MRO and descriptors (hyperdjango.immortal),
# so allocating one and reading through its class take no reference count
# every thread shares.
pin_class(Message)
pin_class(Subscription)
pin_class(Channel)
pin_class(ChannelGroup)
pin_class(ChannelLayer)
pin_class(InMemoryChannelLayer)
pin_class(PgChannelLayer)
pin_class(_Envelope)
pin_class(ChannelBridge)


def get_channel_layer() -> ChannelLayer:
    """Get the global channel layer."""
    if _channel_layer is None:
        raise RuntimeError(
            "No channel layer configured. Call set_channel_layer() first."
        )
    return _channel_layer


def set_channel_layer(layer: ChannelLayer | None):
    """Set the global channel layer."""
    global _channel_layer
    _channel_layer = layer
