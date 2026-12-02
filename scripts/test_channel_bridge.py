#!/usr/bin/env python3
# hyper-test: unit
"""``ChannelBridge`` + ``ws_pump``: channel messages reach a socket without a thread.

What was wrong. Every service that pushed channel or live-query messages to a
WebSocket built its own bridge from the subscriber callback (which runs on the
publishing thread) to the socket (which belongs to one event loop). One of
them, the help-desk agent socket, did it with a ``queue.Queue`` and
``await asyncio.to_thread(queue.get)``: every open socket parked one OS thread
in the default executor for its whole life, so the number of live sockets was
capped by the executor's thread count and every other ``to_thread`` user in
the process queued behind them. The others hand-rolled the
``call_soon_threadsafe`` + ``asyncio.Queue`` + writer task + cleanup sequence,
each with a silent drop on overflow and no metric.

What the fix is. ``channels.ChannelBridge`` is the one crossing: its
``deliver`` is a plain callback any thread may call, it moves the message onto
the consumer's loop and into a bounded queue with a declared overflow policy
(drop oldest, drop newest, or close so the consumer resynchronises), counted
in ``hyperdjango_channels_bridge_dropped_total{policy}``. ``ws_pump`` runs the
socket's reader and writer as two tasks on its loop, dispatches typed client
frames, and ends both sides together, closing the bridge (and every channel
subscription with it) and the socket with the code the end calls for.

What this proves. Two hundred pumped sockets on one loop add no thread; a
publisher on another thread reaches every socket with its messages in
publish order; each overflow policy keeps exactly what it says; a consumer
that falls behind under ``Overflow.CLOSE`` is closed with 1013; a client
close, a failed send, a server-side bridge close and a frame that is not JSON
each end the pump with their own reason and leave no subscription behind;
typed frames reach their handler, ping is answered, an unknown or untyped
frame is answered with an error frame; a handler's exception reaches the
caller after cleanup; a live-query watch delivers through the same bridge;
a plain-function handler is refused.

Measured peak RSS: 70 MB (run JSON peak_rss_mb); a few hundred small messages.
"""

import asyncio
import threading
from dataclasses import dataclass, field

from hyperdjango.channels import (
    ChannelBridge,
    InMemoryChannelLayer,
    Message,
    Overflow,
    PumpEnd,
    ws_pump,
)
from hyperdjango.native import fast_json_dumps
from hyperdjango.realtime import LiveQuery
from hyperdjango.testkit import check, event_wait_ceiling, finish, run_main
from hyperdjango.types import JSONValue
from hyperdjango.websocket import WebSocketDisconnect

SOCKETS = 200
MESSAGES = 50


@dataclass(slots=True)
class FakeSocket:
    """A WebSocket stand-in: frames in through ``inbound``, out into ``sent``."""

    inbound: asyncio.Queue[str | None] = field(default_factory=asyncio.Queue)
    sent: list[JSONValue] = field(default_factory=list)
    closed_with: tuple[int, str] | None = None
    fail_sends: bool = False
    # Set to hold every send until released (a client that stopped reading).
    gate: asyncio.Event | None = None

    async def receive_text(self) -> str:
        item = await self.inbound.get()
        if item is None:
            raise WebSocketDisconnect(1000)
        return item

    async def send_json(self, data: JSONValue) -> None:
        if self.gate is not None:
            await self.gate.wait()
        if self.fail_sends:
            raise WebSocketDisconnect(1006)
        self.sent.append(data)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed_with = (code, reason)

    def client_sends(self, frame: JSONValue) -> None:
        self.inbound.put_nowait(fast_json_dumps(frame).decode())


async def _settle(rounds: int = 20) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


def _publish_from_thread(channel_publish, count: int) -> None:
    """Publish ``count`` numbered messages from a thread with its own loop."""

    async def _run() -> None:
        for n in range(count):
            await channel_publish({"n": n})

    asyncio.run(_run())


async def _many_sockets_no_threads() -> None:
    layer = InMemoryChannelLayer()
    channel = layer.channel("bridge:fanout")
    sockets = [FakeSocket() for _ in range(SOCKETS)]
    threads_before = threading.active_count()
    pumps = []
    for sock in sockets:
        bridge = ChannelBridge(max_queue=MESSAGES * 2)
        bridge.subscribe(channel)
        pumps.append(asyncio.create_task(ws_pump(sock, bridge)))
    await _settle()
    check(
        f"{SOCKETS} pumped sockets add no thread",
        threading.active_count() == threads_before,
        f"before={threads_before} during={threading.active_count()}",
    )
    check(
        "every socket holds one subscription",
        channel.subscriber_count() == SOCKETS,
        f"got {channel.subscriber_count()}",
    )

    publisher = threading.Thread(
        target=_publish_from_thread, args=(channel.publish, MESSAGES)
    )
    publisher.start()
    while publisher.is_alive():
        await asyncio.sleep(0.005)
    publisher.join()
    for _ in range(200):
        if all(len(s.sent) == MESSAGES for s in sockets):
            break
        await asyncio.sleep(0.005)
    expected = [{"n": n} for n in range(MESSAGES)]
    in_order = sum(1 for s in sockets if s.sent == expected)
    check(
        "a publisher on another thread reaches every socket in publish order",
        in_order == SOCKETS,
        f"{in_order}/{SOCKETS} sockets got exactly {MESSAGES} ordered messages",
    )

    for sock in sockets:
        sock.inbound.put_nowait(None)
    ends = await asyncio.gather(*pumps)
    check(
        "a client close ends every pump as CLIENT_CLOSED",
        all(end is PumpEnd.CLIENT_CLOSED for end in ends),
        f"ends={set(ends)}",
    )
    check(
        "no subscription outlives its socket",
        channel.subscriber_count() == 0,
        f"left={channel.subscriber_count()}",
    )


async def _overflow_policies() -> None:
    layer = InMemoryChannelLayer()
    for policy, want in (
        (Overflow.DROP_OLDEST, [7, 8, 9]),
        (Overflow.DROP_NEWEST, [0, 1, 2]),
    ):
        bridge = ChannelBridge(max_queue=3, overflow=policy)
        for n in range(10):
            bridge.deliver(Message(channel="c", data=n))
        got = [(await bridge.get()).data for _ in range(3)]
        check(f"{policy} keeps {want}", got == want, f"got {got}")
        check(f"{policy} counts 7 drops", bridge.dropped == 7, f"{bridge.dropped}")
        bridge.close()
        check(f"{policy} closed bridge yields None", await bridge.get() is None)

    channel = layer.channel("bridge:slow")
    sock = FakeSocket(gate=asyncio.Event())
    bridge = ChannelBridge(max_queue=2, overflow=Overflow.CLOSE)
    bridge.subscribe(channel)
    pump = asyncio.create_task(ws_pump(sock, bridge))
    await _settle()
    for n in range(6):
        await channel.publish({"n": n})
    end = await asyncio.wait_for(pump, event_wait_ceiling())
    check(
        "a consumer past its queue under CLOSE ends FELL_BEHIND",
        end is PumpEnd.FELL_BEHIND,
        f"{end}",
    )
    check(
        "the fallen-behind socket is closed 1013",
        sock.closed_with is not None and sock.closed_with[0] == 1013,
        f"{sock.closed_with}",
    )
    check("the fallen-behind bridge left its channel", channel.subscriber_count() == 0)


async def _ends_and_frames() -> None:
    layer = InMemoryChannelLayer()
    channel = layer.channel("bridge:ends")

    sock = FakeSocket(fail_sends=True)
    bridge = ChannelBridge()
    bridge.subscribe(channel)
    pump = asyncio.create_task(ws_pump(sock, bridge))
    await _settle()
    await channel.publish({"x": 1})
    end = await asyncio.wait_for(pump, event_wait_ceiling())
    check("a failed send ends SEND_FAILED", end is PumpEnd.SEND_FAILED, f"{end}")
    check("a failed send leaves no subscription", channel.subscriber_count() == 0)

    sock = FakeSocket()
    bridge = ChannelBridge()
    bridge.subscribe(channel)
    pump = asyncio.create_task(ws_pump(sock, bridge))
    await _settle()
    bridge.close()
    end = await asyncio.wait_for(pump, event_wait_ceiling())
    check(
        "a server-side bridge close ends BRIDGE_CLOSED",
        end is PumpEnd.BRIDGE_CLOSED,
        f"{end}",
    )
    check(
        "and closes the socket 1000",
        sock.closed_with == (1000, ""),
        f"{sock.closed_with}",
    )

    received: list[dict[str, JSONValue]] = []

    async def on_chat(frame: dict[str, JSONValue]) -> None:
        received.append(frame)

    sock = FakeSocket()
    bridge = ChannelBridge()
    bridge.subscribe(channel)
    pump = asyncio.create_task(ws_pump(sock, bridge, handlers={"chat": on_chat}))
    sock.client_sends({"type": "chat", "text": "hi"})
    sock.client_sends({"type": "ping"})
    sock.client_sends({"type": "nope"})
    sock.client_sends([1, 2])
    sock.inbound.put_nowait("{not json")
    end = await asyncio.wait_for(pump, event_wait_ceiling())
    check(
        "a typed frame reaches its handler",
        received == [{"type": "chat", "text": "hi"}],
        f"{received}",
    )
    check("ping is answered pong", {"type": "pong"} in sock.sent, f"{sock.sent}")
    errors = [
        f
        for f in sock.sent
        if isinstance(f, (dict, frozendict)) and f.get("type") == "error"
    ]
    check(
        "unknown and untyped frames are answered with error frames",
        len(errors) == 2,
        f"{errors}",
    )
    check("a frame that is not JSON ends BAD_FRAME", end is PumpEnd.BAD_FRAME, f"{end}")
    check(
        "and closes the socket 1007",
        sock.closed_with is not None and sock.closed_with[0] == 1007,
    )
    check("a bad frame leaves no subscription", channel.subscriber_count() == 0)

    async def boom(frame: dict[str, JSONValue]) -> None:
        raise LookupError("handler failed")

    sock = FakeSocket()
    bridge = ChannelBridge()
    bridge.subscribe(channel)
    sock.client_sends({"type": "boom"})
    raised = None
    try:
        await asyncio.wait_for(
            ws_pump(sock, bridge, handlers={"boom": boom}), event_wait_ceiling()
        )
    except LookupError as err:
        raised = err
    check("a handler's exception reaches the caller", raised is not None)
    check("after the bridge let go of its channel", channel.subscriber_count() == 0)

    def plain(frame: dict[str, JSONValue]) -> None:
        return None

    refused = False
    try:
        await ws_pump(FakeSocket(), ChannelBridge(), handlers={"x": plain})
    except TypeError:
        refused = True
    check("a plain-function handler is refused", refused)


async def _live_query_through_bridge() -> None:
    layer = InMemoryChannelLayer()
    live = LiveQuery(layer)
    sock = FakeSocket()
    async with ChannelBridge() as bridge:
        with live.connection() as conn:
            conn.watch("Note", bridge.deliver, filters={"room_id": 5})
            pump = asyncio.create_task(ws_pump(sock, bridge))
            await _settle()
            await live.notify_create("Note", 1, {"room_id": 5, "text": "yes"})
            await live.notify_create("Note", 2, {"room_id": 6, "text": "no"})
            await _settle()
            sock.inbound.put_nowait(None)
            await asyncio.wait_for(pump, event_wait_ceiling())
    texts = [
        f["data"]["text"] for f in sock.sent if isinstance(f, dict) and "data" in f
    ]
    check(
        "a live-query watch delivers through the bridge, filtered",
        texts == ["yes"],
        f"{sock.sent}",
    )


async def _run() -> None:
    await _many_sockets_no_threads()
    await _overflow_policies()
    await _ends_and_frames()
    await _live_query_through_bridge()


def main() -> bool:
    asyncio.run(_run())
    return finish()


if __name__ == "__main__":
    run_main(main)
