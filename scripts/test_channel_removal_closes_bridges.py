#!/usr/bin/env python3
"""Removing a channel closes the bridges subscribed to it.

What was wrong. ``ChannelLayer.remove_channel`` cleared the channel's
subscribers and said nothing to them. A :class:`ChannelBridge` subscribed to
the channel is a consumer awaiting ``get()`` on its loop; with its
subscription gone no message could ever reach it again, so it waited
forever — a Server-Sent Events stream built on it held its worker thread
open with nothing to send, and its consumer's ``channel`` ending (``get()``
returning None) never fired.

What the fix is. A subscription may carry ``on_removed``, called once, after
the layer's locks are released, when the layer removes its channel. The
bridge subscribes with its own, which closes the bridge on its consumer's
loop (directly on that loop, ``call_soon_threadsafe`` from any other
thread): ``get()`` returns None, ``async for`` ends, and every other channel
the bridge subscribed to is unsubscribed with it. Every subscriber is told
even when one subscriber's ``on_removed`` raises; the failures are raised
afterwards as one ``ExceptionGroup``.

What this proves, against the in-memory layer and a connected
``PgChannelLayer``: a consumer waiting in ``get()`` wakes with None when the
channel is removed, from its own loop and from another thread; ``async for``
over the bridge ends; a bridge on two channels closes and leaves the other
channel empty; a plain subscriber without ``on_removed`` is dropped as
before; a raising ``on_removed`` does not stop the others being told; the
removed channel's handle is live again on the next subscribe.

Measured peak RSS: 48 MB (run JSON ``peak_rss_mb``); a handful of messages.

# hyper-test: db_isolated
"""

import asyncio
import os
import threading

from hyperdjango.channels import (
    ChannelBridge,
    ChannelLayer,
    InMemoryChannelLayer,
    Message,
    PgChannelLayer,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

#: The bus this file's PgChannelLayer uses: unique per process, since NOTIFY
#: channels are database-wide and other files share the run's database.
BUS = f"hyper_chremove_{os.getpid()}"

#: The longest a consumer is given to wake. A failure detector: the consumer
#: either wakes (the fix) or never does (the defect).
WAKE_BOUND_S = 10.0


async def _arrived(inbox: list[Message]) -> None:
    """Wait until ``inbox`` holds a message: a PostgreSQL layer delivers a
    publish through NOTIFY, after ``publish`` returns."""
    async with asyncio.timeout(WAKE_BOUND_S):
        while not inbox:
            await asyncio.sleep(0.01)


async def _consumer_wakes_with_none(layer: ChannelLayer, label: str) -> None:
    channel = layer.channel(f"{label}:room")
    async with ChannelBridge(max_queue=8) as bridge:
        bridge.subscribe(channel)
        waiting = asyncio.create_task(bridge.get())
        # timing-window: a negative -- nothing is published, so get() cannot
        # complete; the one yield only lets the task start and block in it.
        await asyncio.sleep(0)
        check(
            f"{label}: the consumer is waiting in get()",
            not waiting.done(),
        )
        check(
            f"{label}: remove_channel reports the live channel",
            layer.remove_channel(channel.name) is True,
        )
        got = await asyncio.wait_for(waiting, WAKE_BOUND_S)
        check(f"{label}: get() returns None after the removal", got is None, got)
        check(f"{label}: the bridge is closed", bridge.closed)
        check(
            f"{label}: the bridge holds no subscription",
            bridge.subscription_count() == 0,
            bridge.subscription_count(),
        )
    inbox: list[Message] = []
    channel.subscribe(inbox.append)
    check(
        f"{label}: the removed channel's handle is live again on subscribe",
        channel.name in layer.channel_names(),
        layer.channel_names(),
    )
    await channel.publish({"after": True})
    await _arrived(inbox)
    check(
        f"{label}: and delivers to its new subscriber",
        [m.data for m in inbox] == [{"after": True}],
        [m.data for m in inbox],
    )
    layer.remove_channel(channel.name)


async def _removed_from_another_thread(layer: ChannelLayer, label: str) -> None:
    channel = layer.channel(f"{label}:threaded")
    async with ChannelBridge() as bridge:
        bridge.subscribe(channel)
        waiting = asyncio.create_task(bridge.get())
        # timing-window: a negative -- nothing is published, so get() cannot
        # complete; the one yield only lets the task start and block in it.
        await asyncio.sleep(0)
        remover = threading.Thread(target=layer.remove_channel, args=(channel.name,))
        remover.start()
        got = await asyncio.wait_for(waiting, WAKE_BOUND_S)
        remover.join()
        check(
            f"{label}: a removal on another thread wakes the consumer with None",
            got is None and bridge.closed,
            got,
        )


async def _async_for_ends(layer: ChannelLayer, label: str) -> None:
    channel = layer.channel(f"{label}:feed")
    received: list[Message] = []

    async def consume(bridge: ChannelBridge) -> None:
        async for msg in bridge:
            received.append(msg)

    async with ChannelBridge() as bridge:
        bridge.subscribe(channel)
        consumer = asyncio.create_task(consume(bridge))
        await channel.publish({"n": 1})
        await _arrived(received)
        layer.remove_channel(channel.name)
        await asyncio.wait_for(consumer, WAKE_BOUND_S)
    check(
        f"{label}: async for over the bridge ends at the removal",
        [m.data for m in received] == [{"n": 1}],
        [m.data for m in received],
    )


async def _two_channels(layer: ChannelLayer, label: str) -> None:
    removed = layer.channel(f"{label}:a")
    other = layer.channel(f"{label}:b")
    async with ChannelBridge() as bridge:
        bridge.subscribe(removed)
        bridge.subscribe(other)
        layer.remove_channel(removed.name)
        check(
            f"{label}: a bridge on two channels closes when one is removed",
            await asyncio.wait_for(bridge.get(), WAKE_BOUND_S) is None,
        )
        check(
            f"{label}: and leaves the other channel without its subscription",
            other.subscriber_count() == 0,
            other.subscriber_count(),
        )


async def _plain_and_raising_subscribers(layer: ChannelLayer, label: str) -> None:
    channel = layer.channel(f"{label}:mixed")
    told: list[str] = []
    plain: list[Message] = []

    def boom() -> None:
        told.append("boom")
        raise RuntimeError("subscriber failed")

    channel.subscribe(plain.append)
    channel.subscribe(plain.append, on_removed=boom)
    channel.subscribe(plain.append, on_removed=lambda: told.append("second"))
    try:
        layer.remove_channel(channel.name)
        raised: ExceptionGroup | None = None
    except ExceptionGroup as group:
        raised = group
    check(
        f"{label}: a raising on_removed does not stop the others being told",
        sorted(told) == ["boom", "second"],
        told,
    )
    check(
        f"{label}: its failure is raised as an ExceptionGroup",
        raised is not None
        and len(raised.exceptions) == 1
        and isinstance(raised.exceptions[0], RuntimeError),
        raised,
    )
    check(
        f"{label}: every subscriber was dropped",
        channel.subscriber_count() == 0 and channel.name not in layer.channel_names(),
        channel.subscriber_count(),
    )


async def _all(layer: ChannelLayer, label: str) -> None:
    await _consumer_wakes_with_none(layer, label)
    await _removed_from_another_thread(layer, label)
    await _async_for_ends(layer, label)
    await _two_channels(layer, label)
    await _plain_and_raising_subscribers(layer, label)


async def _in_memory() -> None:
    await _all(InMemoryChannelLayer(), "in-memory")


async def _postgres() -> None:
    layer = PgChannelLayer(database_url=DB_URL, pg_channel=BUS)
    await layer.connect()
    try:
        await _all(layer, "postgres")
    finally:
        await layer.disconnect()


def main() -> bool:
    asyncio.run(_in_memory())
    asyncio.run(_postgres())
    return finish()


if __name__ == "__main__":
    run_main(main)
