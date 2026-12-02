#!/usr/bin/env python3
# hyper-test: unit
"""``ChannelBridge`` serves the feeds and the SSE stream that still crossed by hand.

What was wrong. Three delivery paths in the bundled services crossed from a
publishing thread to a consumer's loop with their own
``call_soon_threadsafe``, and stayed off the platform bridge because it could
not say what they needed. A change hub's in-memory feed subscribes BEFORE it
snapshots its replay ring (so nothing published in between is lost) and then
must skip every live event at or below the snapshot's boundary, or deliver it
twice. Its ledger feed carries only wake-up hints — a subscriber pulls the
events itself — so a burst of wakes must collapse into one pending frame, and
collapsing is not loss: counting it as dropped would make the drop metric
report an outage that never happened. And a configuration service's
Server-Sent Events stream was fed by a watcher thread that runs no event loop,
so it had no way to publish to a channel at all.

What the fix is. ``ChannelBridge.resume_after(position, through)`` skips, at
``get``, every message positioned at or below the replay boundary, queued or
still to arrive, without counting it dropped. ``Overflow.SUPERSEDE`` lets the
newest message replace the oldest pending one, uncounted — with
``max_queue=1`` a burst coalesces into one. A bridge is an async iterator, the
shape an SSE generator consumes. ``Channel.publish_from_thread`` publishes from
a thread with no running loop and refuses on one that has a loop.

What this proves: after ``resume_after`` only messages past the boundary come
out, including ones queued before the call, and nothing counts as dropped; a
SUPERSEDE bridge of one slot holds exactly the newest of a burst and reports
zero drops; iterating a bridge yields its messages in order and ends when it
closes; a watcher thread with no loop reaches a bridge on another loop through
``publish_from_thread``; and ``publish_from_thread`` on a thread running a
loop is refused by name.

Measured peak RSS: 60 MB (run JSON peak_rss_mb); a handful of small messages.
"""

import asyncio
import threading

from hyperdjango.channels import ChannelBridge, InMemoryChannelLayer, Message, Overflow
from hyperdjango.testkit import check, event_wait_ceiling, finish, run_main


def _seq(msg: Message) -> int:
    return msg.data["seq"]


async def resume_rules() -> None:
    print("\n── resume_after skips what the replay delivered ──")
    layer = InMemoryChannelLayer()
    channel = layer.channel("resume")
    async with ChannelBridge(max_queue=100, overflow=Overflow.CLOSE) as bridge:
        bridge.subscribe(channel)
        for seq in range(1, 6):
            await channel.publish({"seq": seq})
        # The replay snapshot covered 1..3; they are already queued.
        bridge.resume_after(_seq, 3)
        for seq in range(6, 8):
            await channel.publish({"seq": seq})
        got = []
        for _ in range(4):
            msg = await bridge.get()
            got.append(msg.data["seq"])
        check(
            "only messages past the boundary are delivered",
            got == [4, 5, 6, 7],
            str(got),
        )
        check("a skipped message is not a drop", bridge.dropped == 0)
        check("a skipped message does not overflow CLOSE", not bridge.fell_behind)


async def supersede_rules() -> None:
    print("\n── SUPERSEDE coalesces without loss accounting ──")
    layer = InMemoryChannelLayer()
    channel = layer.channel("wakes")
    async with ChannelBridge(max_queue=1, overflow=Overflow.SUPERSEDE) as bridge:
        bridge.subscribe(channel)
        for cursor in range(1, 11):
            await channel.publish({"cursor": cursor})
        msg = await bridge.get()
        check("the one slot holds the newest of the burst", msg.data == {"cursor": 10})
        check("no superseded message counts as dropped", bridge.dropped == 0)
        await channel.publish({"cursor": 11})
        check(
            "the next message is delivered on its own",
            (await bridge.get()).data == {"cursor": 11},
        )


async def iteration_rules() -> None:
    print("\n── A bridge is an async iterator ──")
    layer = InMemoryChannelLayer()
    channel = layer.channel("sse")
    bridge = ChannelBridge(max_queue=10, overflow=Overflow.DROP_NEWEST)
    bridge.subscribe(channel)
    for n in range(3):
        await channel.publish({"n": n})

    async def consume() -> list[int]:
        seen = []
        async for msg in bridge:
            seen.append(msg.data["n"])
            if len(seen) == 3:
                bridge.close()
        return seen

    seen = await consume()
    check("iteration yields the messages in order and ends at close", seen == [0, 1, 2])
    check("closing unsubscribed the channel", bridge.subscription_count() == 0)


async def thread_publish_rules() -> None:
    print("\n── publish_from_thread reaches a loop's bridge ──")
    layer = InMemoryChannelLayer()
    channel = layer.channel("watcher")
    async with ChannelBridge(max_queue=10) as bridge:
        bridge.subscribe(channel)

        def watcher() -> None:
            for n in range(3):
                channel.publish_from_thread({"n": n})

        thread = threading.Thread(target=watcher)
        thread.start()
        got = [
            (await asyncio.wait_for(bridge.get(), event_wait_ceiling())).data["n"]
            for _ in range(3)
        ]
        thread.join()
        check("a thread with no loop publishes in order", got == [0, 1, 2], str(got))

    try:
        channel.publish_from_thread({"n": 99})
        check("publish_from_thread on a loop is refused", False)
    except RuntimeError as exc:
        check(
            "publish_from_thread on a loop is refused, naming publish()",
            "await publish()" in str(exc),
            str(exc),
        )


async def run_all() -> None:
    await resume_rules()
    await supersede_rules()
    await iteration_rules()
    await thread_publish_rules()


def main() -> bool:
    asyncio.run(run_all())
    return finish()


if __name__ == "__main__":
    run_main(main)
