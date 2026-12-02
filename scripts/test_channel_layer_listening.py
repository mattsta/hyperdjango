"""A channel layer's readiness says whether a NOTIFY sent now would reach it.

What was wrong: ``PgChannelLayer.is_connected()`` looked only at the publish
connection. The multiplexed LISTEN connection is the native listener's, and its
stats kept every channel "on the wire" after that connection died, until a new
one replaced it — so hypermanager's ``channel_layer`` readiness stayed green
through exactly the outage it existed to catch: a replica that publishes but
hears nothing from the others.

What the fix is: the native listener takes every channel off the wire and
clears its ``connected`` flag the moment its connection is lost (read closed,
a LISTEN write failed, the thread exiting), through the one helper a fresh
connection already used. ``listener_stats`` reports ``missing`` (wanted and not
LISTENed) and ``connected``; ``ListenerStats.listening`` is both;
``PgChannelLayer.is_listening()`` is that, plus the publish handle, and is
vacuously true for a layer that wants no channel.

What this proves, on a real listener: a layer with no channel is listening; a
subscribed one is once its LISTEN is on the wire; when the server terminates
the listener's backend the layer reads as NOT listening (connected False, the
channel missing) — and, after the listener reconnects on its own, listening
again with a second LISTEN written and a NOTIFY delivered. A disconnected
layer is not listening.

Only this file's listener is terminated: its connection carries an
``application_name`` no other file uses, in the run database every file shares.

Peak RSS: about 120 MB.

# hyper-test: db_isolated
"""

import asyncio
import os
from collections.abc import Callable
from dataclasses import dataclass, field

from hyperdjango.app import HyperApp
from hyperdjango.channels import (
    CHANNEL_LAYER_READINESS,
    InMemoryChannelLayer,
    Message,
    PgChannelLayer,
    get_channel_layer,
)
from hyperdjango.database import Database
from hyperdjango.listen import listener_stats
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.pgactivity import activity_rows

_APP_NAME = f"hd_listening_{os.getpid()}"
_BASE_URL = isolated_database_url()
#: This file's listener, and only it, under a name the terminate can select.
DB_URL = f"{_BASE_URL}{'&' if '?' in _BASE_URL else '?'}application_name={_APP_NAME}"
BUS = f"hd_listening_bus_{os.getpid()}"
#: How long a condition is given to come true: the listener reads with a 250 ms
#: timeout and waits 1 s before reconnecting.
_SETTLE_S = 10.0


@dataclass(slots=True)
class _Inbox:
    items: list[object] = field(default_factory=list)

    def __call__(self, msg: Message) -> None:
        self.items.append(msg.data)


async def _wait_for(predicate: Callable[[], bool]) -> bool:
    for _ in range(int(_SETTLE_S / 0.02)):
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return predicate()


async def _terminate_listener(admin: Database) -> int:
    """Terminate this file's LISTEN backend; how many backends that was."""
    rows = await activity_rows(
        admin,
        "SELECT pg_terminate_backend(pid) AS gone FROM pg_stat_activity "
        "WHERE application_name = $1 AND query ILIKE 'LISTEN%'",
        _APP_NAME,
    )
    return sum(1 for row in rows if row["gone"] is True)


async def run() -> None:
    layer = PgChannelLayer(database_url=DB_URL, pg_channel=BUS)
    check("a layer never connected is not listening", not layer.is_listening())
    await layer.connect()
    admin = Database(_BASE_URL)
    await admin.connect()
    try:
        check("a layer that wants no channel is listening", layer.is_listening())
        inbox = _Inbox()
        layer.channel("room").subscribe(inbox)
        check(
            "a subscribed layer is listening once its LISTEN is on the wire",
            await _wait_for(layer.is_listening),
            listener_stats(DB_URL),
        )
        before = listener_stats(DB_URL)
        listens_before = 0 if before is None else before.listens_sent

        terminated = await _terminate_listener(admin)
        check("the listener's backend was terminated", terminated == 1, terminated)
        # The snapshot is taken in the same breath as the answer, so the
        # reconnect that follows cannot overwrite what the outage looked like.
        seen: list[object] = []

        def down() -> bool:
            stats = listener_stats(DB_URL)
            if layer.is_listening() or stats is None:
                return False
            seen.append(stats)
            return True

        check(
            "while its connection is gone, the layer is not listening",
            await _wait_for(down),
            listener_stats(DB_URL),
        )
        outage = seen[-1] if seen else None
        check(
            "the outage reads as one: not connected, the channel missing",
            outage is not None
            and not outage.connected
            and outage.missing == 1
            and outage.on_wire == 0,
            outage,
        )

        check(
            "after the listener reconnects on its own, listening again",
            await _wait_for(layer.is_listening),
            listener_stats(DB_URL),
        )
        after = listener_stats(DB_URL)
        check(
            "the channel was LISTENed again on the new connection",
            after is not None and after.listens_sent > listens_before,
            after,
        )
        await layer.channel("room").publish({"n": 1})
        check(
            "and a NOTIFY reaches it",
            await _wait_for(lambda: inbox.items == [{"n": 1}]),
            inbox.items,
        )
    finally:
        await layer.disconnect()
        await admin.disconnect()
    check("a disconnected layer is not listening", not layer.is_listening())


async def run_install() -> None:
    """``layer.install(app)``: the platform's one readiness rule -- the layer
    is connected and set at startup, cleared at shutdown, and reported as
    ``channel_layer`` through ``is_listening`` (no service spells it)."""
    app = HyperApp()
    layer = PgChannelLayer(database_url=DB_URL, pg_channel=BUS + "_install")
    layer.install(app)
    app.mount_health()
    check(
        "install registers the platform-named readiness check",
        CHANNEL_LAYER_READINESS == "channel_layer"
        and CHANNEL_LAYER_READINESS in app._health_checks,
        sorted(app._health_checks),
    )
    await app.startup()
    try:
        check(
            "the installed layer is connected and is the process's layer",
            get_channel_layer() is layer and layer.is_listening(),
        )
    finally:
        await app.shutdown()
    check("shutdown releases it", not layer.is_listening())
    memory = InMemoryChannelLayer()
    check("an in-process layer is always listening", memory.is_listening())


def main() -> bool:
    asyncio.run(run())
    asyncio.run(run_install())
    return finish()


if __name__ == "__main__":
    run_main(main)
