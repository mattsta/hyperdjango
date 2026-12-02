"""A PgChannelLayer delivers another process's messages after the loop that
connected it has finished.

What was wrong: ``PgChannelLayer.connect()`` captured the running event loop
and delivered every inbound NOTIFY on it. On the native server the layer is
connected by a startup hook, on a loop that has finished before the first
request is served, so every message published by ANOTHER process arrived at
the listener thread, found no running loop, was logged ("no running event
loop for delivery") and dropped. A HyperPager dashboard on one replica saw
only the incident moves made through that replica: the soak (PagerPlan H6),
two replicas with twenty live dashboards each, counted each dashboard
receiving half of the moves.

What the fix is: a connected layer delivers on a loop of its own, on a
thread of its own, from ``connect()`` to ``disconnect()``.

What this proves, on a real listener: a layer connected inside an
``asyncio.run`` that then returns -- the startup hook's shape -- receives a
message another layer (another origin, as another process is) publishes
afterwards, to a plain callback and to an async one; after ``disconnect()``
its delivery thread has ended.

Peak RSS: 81 MB measured.

# hyper-test: db_isolated
"""

import asyncio
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

from hyperdjango.channels import Message, PgChannelLayer
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
BUS = f"hd_delivery_loop_{os.getpid()}"
CHANNEL = "room"

# timing-window: failure bounds only -- each wait ends the moment its
# condition holds (the listener reads with a 250 ms timeout).
_SETTLE_S = 15.0


@dataclass(slots=True)
class _Inbox:
    """Every message a callback was handed, and the moment the expected count
    arrived."""

    expected: int
    items: list[object] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)
    arrived: threading.Event = field(default_factory=threading.Event)

    def take(self, msg: Message) -> None:
        with self.lock:
            self.items.append(msg.data)
            if len(self.items) >= self.expected:
                self.arrived.set()


def _settled(predicate: Callable[[], bool]) -> bool:
    done = threading.Event()

    def poll() -> None:
        while not done.wait(0.02):
            if predicate():
                done.set()

    watcher = threading.Thread(target=poll, daemon=True)
    watcher.start()
    done.wait(_SETTLE_S)
    done.set()
    watcher.join()
    return predicate()


def main() -> bool:
    receiver = PgChannelLayer(database_url=DB_URL, pg_channel=BUS)
    sender = PgChannelLayer(database_url=DB_URL, pg_channel=BUS)
    plain = _Inbox(expected=1)
    awaited = _Inbox(expected=1)

    async def take_async(msg: Message) -> None:
        await asyncio.sleep(0)
        awaited.take(msg)

    async def connect_receiver() -> None:
        await receiver.connect()
        channel = receiver.channel(CHANNEL)
        channel.subscribe(plain.take)
        channel.subscribe(take_async)

    # Connected the way a native server's startup hook connects it: on a loop
    # that is finished once this call returns.
    asyncio.run(connect_receiver())
    check(
        "the receiving layer is listening",
        _settled(receiver.is_listening),
        repr(receiver.is_listening()),
    )
    delivery_thread = receiver._loop_thread  # noqa: SLF001 -- the subject itself

    async def publish() -> None:
        await sender.connect()
        await sender.channel(CHANNEL).publish({"n": 1})

    asyncio.run(publish())
    check(
        "a message another layer published reaches a plain callback, after the "
        "loop that connected the receiver has finished",
        plain.arrived.wait(_SETTLE_S) and plain.items == [{"n": 1}],
        repr(plain.items),
    )
    check(
        "and an async callback (run on the layer's own delivery loop)",
        awaited.arrived.wait(_SETTLE_S) and awaited.items == [{"n": 1}],
        repr(awaited.items),
    )

    async def disconnect() -> None:
        await receiver.disconnect()
        await sender.disconnect()

    asyncio.run(disconnect())
    check(
        "after disconnect the delivery thread has ended",
        delivery_thread is not None and not delivery_thread.is_alive(),
        repr(delivery_thread),
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
