"""PostgreSQL LISTEN for any number of receivers: the process's one authority.

The native listener (``_db_listen``) holds ONE connection per database and
keeps ONE callback per channel: the first registered. A second registration
on the same channel was silently ignored, so two parts of a process that each
wanted a channel's NOTIFYs — an application's ``@app.listen``, a channel layer,
a job system's workers waiting for their queue — could not both have them,
and nothing said so. This module is the router every one of them goes
through:

* :func:`subscribe` adds a receiver for ``(database URL, channel)``. The first
  receiver of a channel LISTENs on it; any number more share that LISTEN.
* every NOTIFY on the channel reaches every receiver, in subscription order.
  A receiver that raises is logged and counted, and the others still get the
  NOTIFY (they run on the native listener's thread, which has no caller).
* :meth:`Subscription.close` removes the receiver. The last one on a channel
  UNLISTENs.
* :func:`on_loop` wraps a receiver to run on an asyncio loop, through
  ``call_soon_threadsafe``, never on the listener thread: what code waiting
  in a coroutine needs. A loop that has closed drops the NOTIFY silently (its
  waiters are gone).

Receivers are called as ``receiver(payload)``; the channel is the
subscription's own.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

from hyperdjango._hyperdjango_native import _db_listen, _db_listener_stats, _db_unlisten
from hyperdjango.immortal import pin_class
from hyperdjango.logging import logger
from hyperdjango.telemetry import metrics as _tel_metrics

type Receiver = Callable[[str], None]

_receiver_errors_total = _tel_metrics.CounterVec(
    "hyperdjango_listen_receiver_errors_total",
    "NOTIFY deliveries a LISTEN receiver raised on (logged; the other "
    "receivers still got the NOTIFY), by channel.",
    label_names=("channel",),
)


@dataclass(slots=True)
class _Channel:
    """The receivers of one (database URL, channel), in subscription order."""

    receivers: tuple[tuple[int, Receiver], ...] = ()


@dataclass(slots=True)
class _Hub:
    lock: threading.Lock = field(default_factory=threading.Lock)
    channels: dict[tuple[str, str], _Channel] = field(default_factory=dict)
    next_id: int = 1


_hub = _Hub()


@dataclass(frozen=True, slots=True)
class Subscription:
    """One receiver of one channel; :meth:`close` ends it (idempotent)."""

    database_url: str
    channel: str
    subscription_id: int

    def close(self) -> None:
        """Stop delivering to this receiver; the channel's last UNLISTENs."""
        key = (self.database_url, self.channel)
        with _hub.lock:
            held = _hub.channels.get(key)
            if held is None:
                return
            kept = tuple(r for r in held.receivers if r[0] != self.subscription_id)
            if len(kept) == len(held.receivers):
                return
            if kept:
                held.receivers = kept
                return
            del _hub.channels[key]
            _db_unlisten(self.database_url, self.channel)


def subscribe(database_url: str, channel: str, receiver: Receiver) -> Subscription:
    """Deliver every NOTIFY on ``channel`` (of the database at
    ``database_url``) to ``receiver`` until the subscription is closed.
    Raises what the native LISTEN raises, having subscribed nothing."""
    key = (database_url, channel)
    with _hub.lock:
        sub_id = _hub.next_id
        _hub.next_id += 1
        held = _hub.channels.get(key)
        if held is None:
            _db_listen(database_url, channel, _router(key))
            _hub.channels[key] = _Channel(((sub_id, receiver),))
        else:
            held.receivers = (*held.receivers, (sub_id, receiver))
    return Subscription(database_url, channel, sub_id)


def receivers_of(database_url: str, channel: str) -> int:
    """How many receivers ``channel`` has in this process (0: not LISTENed)."""
    held = _hub.channels.get((database_url, channel))
    return 0 if held is None else len(held.receivers)


def _router(key: tuple[str, str]) -> Callable[[str, str], None]:
    """The one callback the native listener keeps for ``key``'s channel.
    Called only on the listener's thread; dropped with the listener."""

    def route(pg_channel: str, payload: str) -> None:
        held = _hub.channels.get(key)
        if held is None:
            return
        # A tuple replaced whole under the lock: reading it here needs none.
        for _, receiver in held.receivers:
            try:
                receiver(payload)
            # blind-except: the listener thread has no caller; one receiver's
            # failure must not cost the others their NOTIFY. Logged, counted.
            except Exception as exc:
                _receiver_errors_total.inc_tuple((pg_channel,))
                logger.opt(exception=exc).error(
                    "a LISTEN receiver on {channel} raised; the others still "
                    "got the NOTIFY",
                    channel=pg_channel,
                )

    return route


def on_loop(loop: asyncio.AbstractEventLoop, receiver: Receiver) -> Receiver:
    """``receiver`` run on ``loop`` (``call_soon_threadsafe``) rather than on
    the listener thread; a NOTIFY for a loop that has closed is dropped."""

    def deliver(payload: str) -> None:
        if loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(receiver, payload)
        except RuntimeError:
            # The loop closed between the check and the call: its waiters
            # are gone, and so is anyone to tell.
            return

    return deliver


@dataclass(frozen=True, slots=True)
class ListenerStats:
    """What the process's listener for one database holds.

    ``wanted`` is how many PostgreSQL channels some registrant in the process
    wants LISTENed, ``on_wire`` how many the listener has LISTENed on its
    current connection; the two agree once the listener has caught up (it
    settles at most a read timeout after a change). ``listens_sent`` and
    ``unlistens_sent`` count the statements it has written, across every
    connection it has had; ``unanswered`` is how many written on the current
    connection the server has not finished yet; ``disagreeing`` how many
    channels are wanted and not LISTENed, or LISTENed and not wanted;
    ``missing`` how many are wanted and not LISTENed — channels a NOTIFY sent
    now would not reach; ``connected`` whether the listener holds a connection
    at all. A lost connection clears ``connected`` and takes every channel off
    the wire at once, so an outage reads as one, not as the LISTEN list the
    dead connection had.

    :attr:`settled` is the moment the server's LISTEN list for the process is
    exactly what the process wants: a NOTIFY committed after it reaches every
    wanted channel and no other. :attr:`listening` is the weaker readiness
    question: connected, and every wanted channel LISTENed (a pending UNLISTEN
    does not make a listener unready).
    """

    wanted: int
    on_wire: int
    listens_sent: int
    unlistens_sent: int
    unanswered: int
    disagreeing: int
    missing: int
    connected: bool

    @property
    def settled(self) -> bool:
        """Every wanted channel LISTENed, nothing else, and the server has read it."""
        return self.disagreeing == 0 and self.unanswered == 0

    @property
    def listening(self) -> bool:
        """Connected, and every wanted channel LISTENed on that connection."""
        return self.connected and self.missing == 0

    @property
    def delivering(self) -> bool:
        """Listening, and the server has finished every statement the
        listener wrote: a NOTIFY committed from now on reaches every wanted
        channel. What a receiver that announces "tell me" (a parked worker
        publishing its demand) must wait for before announcing it."""
        return self.listening and self.unanswered == 0


def listener_stats(database_url: str) -> ListenerStats | None:
    """The process listener's state for ``database_url``; None if it never started."""
    raw = _db_listener_stats(database_url)
    if raw is None:
        return None
    (
        wanted,
        on_wire,
        listens_sent,
        unlistens_sent,
        unanswered,
        disagreeing,
        missing,
        connected,
    ) = raw
    return ListenerStats(
        wanted=wanted,
        on_wire=on_wire,
        listens_sent=listens_sent,
        unlistens_sent=unlistens_sent,
        unanswered=unanswered,
        disagreeing=disagreeing,
        missing=missing,
        connected=connected == 1,
    )


#: How often :func:`until_delivering` reads the listener's state. The
#: listener sends its LISTENs on its own thread right after ``subscribe``
#: returns, so the wait is normally one round trip.
_DELIVERING_POLL_SECONDS = 0.005


async def until_delivering(database_url: str, *, timeout_seconds: float) -> bool:
    """Wait, at most ``timeout`` seconds, until the process's listener for
    ``database_url`` is :attr:`ListenerStats.delivering`; answers whether it
    is.

    ``subscribe`` registers a channel and returns; the LISTEN reaches the
    server after. A NOTIFY committed in between reaches nobody, so code that
    publishes "wake me" right after subscribing (and then relies on being
    woken) waits here first. False means the listener is not live -- no
    connection, or the server has not answered -- and wakeups cannot be
    relied on until it is.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    while True:
        stats = listener_stats(database_url)
        if stats is not None and stats.delivering:
            return True
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(_DELIVERING_POLL_SECONDS)


for _cls in (Subscription, _Channel, _Hub, ListenerStats):
    pin_class(_cls)
del _cls

__all__ = [
    "ListenerStats",
    "Receiver",
    "Subscription",
    "listener_stats",
    "on_loop",
    "receivers_of",
    "subscribe",
    "until_delivering",
]
