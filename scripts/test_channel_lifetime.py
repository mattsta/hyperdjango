#!/usr/bin/env python3
"""A channel lives while it has subscribers, and a model change publishes lock-free.

What was wrong. ``ChannelLayer.channel(name)`` put every channel it was ever
asked for into ``layer._channels`` and nothing took one out, so a server whose
channel names come from clients (a room id, a ticket id, a model name in
``/ws/live?models=``) held one ``Channel`` — with its history of up to 100
messages — for every name any client ever sent, for the life of the process.
``PgChannelLayer`` added one LISTEN per name on its listener connection, and
the native listener has no UNLISTEN, so those grew the same way; PostgreSQL
checks each notification against a session's LISTEN list one entry at a time.
``LiveQuery`` looked its model channel up through ``ChannelLayer.channel()``
on every publish, taking the layer's lock, then took the channel's mutex for a
history nobody reads and the LiveQuery's lock to copy the handler list: three
process-wide locks every worker thread queued on after every save of a
watched model.

What the fix is. A channel is live — held by the layer, listed, routed to,
counted against ``CHANNELS_MAX_LIVE`` — while it has a subscriber or a present
user or was created with ``retain=True``. The subscribe or join that makes it
live and the unsubscribe or leave that empties it both change it under the
layer's lock and the channel's lock, re-reading it, so a subscribe racing the
removal either lands before it (and the removal does not happen) or makes the
channel live again. Every channel object still referenced is indexed weakly by
name, so a caller holding a handle across a removal holds the channel of that
name, not an orphan. Past ``CHANNELS_MAX_LIVE`` the subscribe or join is
refused by name. History is the live channel's and is dropped at removal.
``PgChannelLayer`` LISTENs on a channel's PostgreSQL channel while it is live
and UNLISTENs at removal (``scripts/test_channel_listen_lifetime.py`` holds
that half), routing each NOTIFY to every layer in the process by an envelope
that names the channel. ``LiveQuery`` keeps its model
channels (bounded), gives them no history, and reads its handlers as a tuple.

What this proves. Subscribe/unsubscribe and join/leave churn over thousands of
names leaves no live channel and no channel object; a held handle survives its
channel's removal and becomes live again; concurrent subscribe/publish/
unsubscribe on shared names never loses a delivery to a registered subscriber
and ends with nothing live; the bound refuses by name, leaks nothing, frees on
unsubscribe, and refuses a LiveQuery watch without holding the connection's
place; history is dropped at removal, kept by ``retain=True``, and
``subscribe_with_history`` is exactly-once across removal and return under a
concurrent publisher; a LiveQuery publish takes no layer, channel or LiveQuery
lock and hostile model names cannot grow its map; a ``websocket_channel_handler``
connection leaves nothing behind; churning thousands of channel names pairs
every LISTEN with its UNLISTEN; and against PostgreSQL, a churn leaves the
listener holding only the live channel, two layers in one process both
receive through one shared LISTEN, disconnecting both releases it, and a
message whose envelope is under 8000 characters but over 8000 bytes is staged
and delivered rather than refused by the server.

``pg_listening_channels()`` is session-local, so it cannot see the native
listener's connection; the listener's LISTEN list is read from
``listener_stats()``, which the listener thread keeps.

Measured peak RSS: 159 MB (run JSON ``peak_rss_mb``).

# hyper-test: db_isolated
"""

import asyncio
import gc
import os
import threading
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field

import hyperdjango.listen as listen_mod
from hyperdjango.channels import (
    CHANNELS_LIMIT_SETTING,
    ChannelLimitError,
    InMemoryChannelLayer,
    Message,
    PgChannelLayer,
    websocket_channel_handler,
)
from hyperdjango.clock import utc_now
from hyperdjango.realtime import (
    _MODEL_CHANNEL_CACHE_MAX,
    LiveQuery,
    ModelChange,
)
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)

DB_URL = isolated_database_url()

#: Distinct channel names one churn test runs through.
CHURN_NAMES = 5_000

#: Threads and iterations of the concurrent subscribe/publish/unsubscribe test.
RACE_THREADS = 8
RACE_ITERATIONS = 1_500
RACE_NAMES = 4

#: The bus this file's PgChannelLayers use: unique per process, since NOTIFY
#: channels are database-wide and other files share the run's database.
BUS = f"hyper_chlife_{os.getpid()}"


def _drive[T](coro: Coroutine[None, None, T]) -> T:
    """Run a coroutine that never suspends (a local publish) to completion."""
    try:
        coro.send(None)
    except StopIteration as done:
        return done.value
    coro.close()
    raise RuntimeError("the coroutine suspended")


@dataclass(slots=True)
class _Inbox:
    """Every message data one subscriber received, in order."""

    items: list[object] = field(default_factory=list)

    def __call__(self, msg: Message) -> None:
        self.items.append(msg.data)


@dataclass(slots=True)
class _CountingLock:
    """A lock that counts how often it is taken."""

    inner: threading.Lock = field(default_factory=threading.Lock)
    taken: int = 0

    def __enter__(self) -> bool:
        self.inner.acquire()
        self.taken += 1
        return True

    def __exit__(self, *_exc: object) -> None:
        self.inner.release()


def _live(layer: InMemoryChannelLayer | PgChannelLayer) -> list[str]:
    return sorted(layer.channel_names())


# ── lifetime follows the subscribers ─────────────────────────────────────────


def test_churn_leaves_nothing() -> None:
    layer = InMemoryChannelLayer()
    delivered = 0
    for n in range(CHURN_NAMES):
        inbox = _Inbox()
        ch = layer.channel(f"room:{n}")
        sid = ch.subscribe(inbox)
        _drive(ch.publish(n))
        delivered += len(inbox.items)
        ch.unsubscribe(sid)
    check("every churned subscriber got its message", delivered == CHURN_NAMES)
    check("subscribe/unsubscribe churn leaves no live channel", _live(layer) == [])
    del ch
    gc.collect()
    check(
        "and no channel object once nobody holds one",
        len(layer._handles) == 0,
        len(layer._handles),
    )

    still_live_after_one_leave = 0
    for n in range(CHURN_NAMES):
        ch = layer.channel(f"presence:{n}")
        ch.join(f"user{n}")
        ch.join(f"user{n}")
        ch.leave(f"user{n}")
        still_live_after_one_leave += ch._live
        ch.leave(f"user{n}")
    check(
        "a user present on two connections keeps the channel live after one leaves",
        still_live_after_one_leave == CHURN_NAMES,
        still_live_after_one_leave,
    )
    check("join/leave churn leaves no live channel", _live(layer) == [])

    ch = layer.channel("never-subscribed")
    _drive(ch.publish("into the void"))
    check(
        "a channel only published on is never live and keeps no history",
        _live(layer) == [] and ch.history() == [],
    )


def test_held_handle_survives_removal() -> None:
    layer = InMemoryChannelLayer()
    held = layer.channel("lobby")
    first = _Inbox()
    sid = held.subscribe(first)
    check("a subscribe makes the channel live", _live(layer) == ["lobby"])
    held.unsubscribe(sid)
    check("the last unsubscribe removes it", _live(layer) == [])
    check(
        "a held handle is still the channel of its name",
        layer.channel("lobby") is held,
    )
    second = _Inbox()
    held.subscribe(second)
    check(
        "subscribing through the held handle makes it live again",
        _live(layer) == ["lobby"],
    )
    _drive(layer.channel("lobby").publish("after"))
    check(
        "a publish through a fresh lookup reaches the held handle's subscriber",
        second.items == ["after"] and first.items == [],
        (first.items, second.items),
    )


def test_concurrent_subscribe_during_removal() -> None:
    layer = InMemoryChannelLayer()
    names = [f"race:{i}" for i in range(RACE_NAMES)]
    lost: list[tuple[int, int]] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(RACE_THREADS)

    def worker(index: int) -> None:
        try:
            barrier.wait()
            for i in range(RACE_ITERATIONS):
                name = names[(index + i) % RACE_NAMES]
                inbox = _Inbox()
                sid = layer.channel(name).subscribe(inbox)
                token = (index, i)
                _drive(layer.channel(name).publish(token))
                if token not in inbox.items:
                    lost.append(token)
                layer.channel(name).unsubscribe(sid)
        # blind-except: a worker's failure is collected and asserted below.
        except BaseException as err:
            errors.append(err)

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(RACE_THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check("no worker raised", errors == [], repr(errors[:3]))
    check(
        "a subscriber registered while other threads removed and re-made its "
        "channel received every message published after it registered",
        lost == [],
        f"{len(lost)} lost, first {lost[:5]}",
    )
    check("the race ends with nothing live", _live(layer) == [])
    check(
        "and with no subscriber anywhere",
        all(layer.channel(n).subscriber_count() == 0 for n in names),
    )


# ── the bound ────────────────────────────────────────────────────────────────


def test_bound_refused_by_name() -> None:
    layer = InMemoryChannelLayer()
    with override_setting(CHANNELS_LIMIT_SETTING, 3):
        held = [layer.channel(f"b{i}") for i in range(3)]
        sids = [ch.subscribe(_Inbox()) for ch in held]
        extra = layer.channel("b-extra")
        try:
            extra.subscribe(_Inbox())
            refused = ""
        except ChannelLimitError as err:
            refused = str(err)
        check(
            "one channel past the bound is refused naming the setting, its value "
            "and the channel",
            f"{CHANNELS_LIMIT_SETTING}=3" in refused and "'b-extra'" in refused,
            refused,
        )
        check(
            "the refused subscribe registered nothing",
            extra.subscriber_count() == 0 and "b-extra" not in layer.channel_names(),
        )
        try:
            extra.join("u1")
            join_refused = False
        except ChannelLimitError:
            join_refused = True
        check(
            "a join past the bound is refused too",
            join_refused and extra.presence() == [],
        )
        more = held[0].subscribe(_Inbox())
        check("an already-live channel still takes subscribers at the bound", more > 0)
        try:
            layer.channel("b-retained", retain=True)
            retain_refused = False
        except ChannelLimitError:
            retain_refused = True
        check("retain=True past the bound is refused", retain_refused)

        live = LiveQuery(layer)
        with live.connection() as conn:
            try:
                conn.watch("Post", _Inbox())
                watch_refused = False
            except ChannelLimitError:
                watch_refused = True
            check(
                "a LiveQuery watch past the bound is refused and holds no place "
                "on its connection",
                watch_refused and conn.subscription_count() == 0,
                conn.subscription_count(),
            )

        held[1].unsubscribe(sids[1])
        extra.subscribe(_Inbox())
        check(
            "an unsubscribe frees a place for the refused channel",
            "b-extra" in layer.channel_names() and len(layer.channel_names()) == 3,
        )


# ── history ──────────────────────────────────────────────────────────────────


def test_history_rules() -> None:
    layer = InMemoryChannelLayer()
    ch = layer.channel("hist", max_history=10)
    sid = ch.subscribe(_Inbox())
    _drive(ch.publish("m1"))
    _drive(ch.publish("m2"))
    ch.unsubscribe(sid)
    _drive(ch.publish("while idle"))
    sid, replay = ch.subscribe_with_history(_Inbox())
    check(
        "a channel's history is dropped when it is removed, and nothing is kept "
        "while it is not live",
        replay == [],
        [m.data for m in replay],
    )
    ch.unsubscribe(sid)

    kept = layer.channel("kept", max_history=10, retain=True)
    _drive(kept.publish("k1"))
    check(
        "a retained channel is live with nobody subscribed",
        "kept" in layer.channel_names(),
    )
    sid = kept.subscribe(_Inbox())
    kept.unsubscribe(sid)
    _drive(kept.publish("k2"))
    _sid, replay = kept.subscribe_with_history(_Inbox())
    check(
        "a retained channel keeps its history across empty periods",
        [m.data for m in replay] == ["k1", "k2"],
        [m.data for m in replay],
    )


def test_history_exactly_once_across_removal() -> None:
    """A publisher runs while two subscribers cycle, so the channel keeps being
    removed and re-made; every cycle's replay and deliveries must join without
    a gap or an overlap."""
    layer = InMemoryChannelLayer()
    name = "seq"
    stop = threading.Event()
    published = [0]
    bad: list[str] = []
    # One tally per cycler, summed at the end: a shared `+= 1` from two
    # threads loses updates on the free-threaded build.
    cycles = [0, 0]
    publisher_channel = layer.channel(name, max_history=20_000)

    def publisher() -> None:
        seq = 0
        while not stop.is_set():
            seq += 1
            _drive(publisher_channel.publish(seq))
        published[0] = seq

    def cycler(index: int) -> None:
        for _ in range(400):
            inbox = _Inbox()
            sid, replay = layer.channel(name).subscribe_with_history(
                inbox, history_limit=20_000
            )
            for _spin in range(50):
                if len(inbox.items) >= 3:
                    break
                threading.Event().wait(0.0002)
            layer.channel(name).unsubscribe(sid)
            hist = [m.data for m in replay]
            got = list(inbox.items)
            seqs = hist + got
            if any(b <= a for a, b in zip(seqs, seqs[1:])):
                bad.append(f"not strictly increasing: {hist[-3:]} | {got[:3]}")
            if len(got) > 1 and got[-1] - got[0] != len(got) - 1:
                bad.append(f"a gap while subscribed: {got[:5]}…")
            if hist and got and hist[-1] + 1 != got[0]:
                bad.append(f"replay and deliveries do not join: {hist[-1]} → {got[0]}")
            cycles[index] += 1

    pub = threading.Thread(target=publisher)
    subs = [threading.Thread(target=cycler, args=(i,)) for i in range(2)]
    pub.start()
    for t in subs:
        t.start()
    for t in subs:
        t.join()
    stop.set()
    pub.join()
    check(
        "subscribe_with_history is exactly-once across removal and re-creation "
        "under a concurrent publisher",
        bad == [] and sum(cycles) == 800,
        f"cycles={sum(cycles)} published={published[0]} first={bad[:3]}",
    )
    check("the cycling ends with nothing live", _live(layer) == [])


# ── LiveQuery ────────────────────────────────────────────────────────────────


def test_livequery_publish_takes_no_lock() -> None:
    layer = InMemoryChannelLayer()
    live = LiveQuery(layer)
    inbox = _Inbox()
    sid = live.watch("Post", inbox, filters={"room_id": 1})
    change = ModelChange(
        model_name="Post",
        action="update",
        pk=1,
        timestamp=utc_now(),
        data={"room_id": 1},
    )
    _drive(live._notify_now(change))
    layer_lock = _CountingLock()
    channel_lock = _CountingLock()
    live_lock = _CountingLock()
    layer._lock = layer_lock
    ch = live._model_channel("Post")
    ch._lock = channel_lock
    live._lock = live_lock
    for _ in range(100):
        _drive(live._notify_now(change))
    check(
        "a LiveQuery publish takes neither the layer's lock, the model channel's "
        "lock nor the LiveQuery's lock",
        (layer_lock.taken, channel_lock.taken, live_lock.taken) == (0, 0, 0),
        (layer_lock.taken, channel_lock.taken, live_lock.taken),
    )
    check("and still delivers every change", len(inbox.items) == 101, len(inbox.items))

    live.unwatch(sid)
    check("the model channel leaves the layer with its last watch", _live(layer) == [])
    again = _Inbox()
    live.watch("Post", again)
    _drive(live._notify_now(change))
    check(
        "the remembered channel is still the model's after removal and return",
        len(again.items) == 1
        and live._model_channel("Post") is layer.channel("livequery:Post"),
    )


def test_livequery_hostile_names() -> None:
    layer = InMemoryChannelLayer()
    live = LiveQuery(layer)
    for n in range(CHURN_NAMES):
        with live.connection() as conn:
            conn.watch(f"Model{n}", _Inbox())
    check(
        "watch churn over client-chosen model names leaves no live channel and "
        "remembers none",
        _live(layer) == []
        and live._model_channels == {}
        and live.watched_models() == [],
        (len(layer.channel_names()), len(live._model_channels)),
    )
    for n in range(_MODEL_CHANNEL_CACHE_MAX + 100):
        _drive(
            live._notify_now(
                ModelChange(
                    model_name=f"Pub{n}", action="create", pk=n, timestamp=utc_now()
                )
            )
        )
    check(
        "the publish-side map is bounded",
        len(live._model_channels) == _MODEL_CHANNEL_CACHE_MAX,
        len(live._model_channels),
    )


# ── the WebSocket bridge ─────────────────────────────────────────────────────


@dataclass(slots=True)
class _FakeWS:
    """A client that connects, sends nothing and leaves."""

    sent: list[object] = field(default_factory=list)

    async def send_json(self, data: object) -> None:
        self.sent.append(data)

    async def send_text(self, text: str) -> None:
        self.sent.append(text)

    async def iter_text(self):
        for text in ():
            yield text


def test_websocket_handler_leaves_nothing() -> None:
    layer = InMemoryChannelLayer()

    async def serve(n: int) -> None:
        await websocket_channel_handler(
            _FakeWS(), layer.channel(f"ws:{n}"), user_id=f"u{n}"
        )

    for n in range(200):
        asyncio.run(serve(n))
    check("a WebSocket connection's channel leaves with it", _live(layer) == [])


# ── PostgreSQL ───────────────────────────────────────────────────────────────


def test_pg_churn_listens_follow_lifetime() -> None:
    listens: list[str] = []
    unlistens: list[str] = []
    real_listen, real_unlisten = listen_mod._db_listen, listen_mod._db_unlisten
    listen_mod._db_listen = lambda url, ch, cb: listens.append(ch)
    listen_mod._db_unlisten = lambda url, ch: unlistens.append(ch)
    try:
        # db-url-fixture: the listener calls are replaced above, so the
        # layer's database is never dialed; _start_listener is what connect()
        # runs after opening it.
        layer = PgChannelLayer(database_url="postgres://churn/only", pg_channel=BUS)
        layer._start_listener()
        for n in range(CHURN_NAMES):
            ch = layer.channel(f"Room {n}: ünïcode/{'x' * (n % 90)}")
            ch.unsubscribe(ch.subscribe(_Inbox()))
        check(
            "churning thousands of channel names LISTENs each while it is live "
            "and UNLISTENs it when it empties",
            len(listens) == CHURN_NAMES and listens == unlistens,
            (len(listens), len(unlistens)),
        )
        check(
            "every wire name is a PostgreSQL identifier however long the name",
            all(len(w.encode()) <= 63 for w in listens),
        )
        check("and leaves no live channel", _live(layer) == [])
    finally:
        listen_mod._db_listen = real_listen
        listen_mod._db_unlisten = real_unlisten
    for bad in ("Hyper", "has-dash", "9lives", "x" * 64, ""):
        try:
            PgChannelLayer(database_url=DB_URL, pg_channel=bad)
            refused = False
        except ValueError:
            refused = True
        check(f"pg_channel {bad[:10]!r} is refused", refused)


async def _wait_for(predicate: Callable[[], bool], seconds: float = 5.0) -> bool:
    for _ in range(int(seconds / 0.02)):
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return predicate()


async def _pg_cross_process() -> None:
    node_a = PgChannelLayer(database_url=DB_URL, pg_channel=BUS)
    node_b = PgChannelLayer(database_url=DB_URL, pg_channel=BUS)
    calls: list[str] = []
    real = listen_mod._db_listen

    def counting(url: str, ch: str, cb: Callable[[str, str], None]) -> int:
        calls.append(ch)
        return real(url, ch, cb)

    listen_mod._db_listen = counting
    await node_a.connect()
    await node_b.connect()
    try:
        room = _Inbox()
        node_a.channel("room:1").subscribe(room)
        for n in range(300):
            ch = node_a.channel(f"churn:{n}")
            ch.unsubscribe(ch.subscribe(_Inbox()))
        echo = _Inbox()
        node_b.channel("room:1").subscribe(echo)
        check("the churn left only room:1 live on node A", _live(node_a) == ["room:1"])

        # The listener thread writes the LISTEN on its own connection; a NOTIFY
        # committed before the server finished it is not delivered to it.
        # Settled means the server's LISTEN list is exactly what the process
        # wants, and has been read.
        def settled() -> bool:
            stats = listen_mod.listener_stats(DB_URL)
            return stats is not None and stats.settled and stats.wanted == 1

        listening = await _wait_for(settled)
        check(
            "the listener settled on room:1's one LISTEN (the churn's were released)",
            listening,
            listen_mod.listener_stats(DB_URL),
        )
        await node_b.channel("room:1").publish({"n": 1})
        await node_b.channel("churn:7").publish({"n": "to nobody"})
        arrived = await _wait_for(lambda: room.items == [{"n": 1}])
        check(
            "a NOTIFY from another layer in the process reaches node A's live "
            "channel through the bus, once",
            arrived,
            room.items,
        )
        check(
            "node B's own subscriber got its publish once (its echo is dropped)",
            echo.items == [{"n": 1}],
            echo.items,
        )
        await node_a.channel("room:1").publish({"n": 2})
        arrived = await _wait_for(lambda: echo.items == [{"n": 1}, {"n": 2}])
        check(
            "node B receives node A's publish too: both layers are routed the bus",
            arrived and room.items == [{"n": 1}, {"n": 2}],
            (room.items, echo.items),
        )

        wide = "€" * 3_000
        await node_b.channel("room:1").publish({"wide": wide})
        arrived = await _wait_for(lambda: len(room.items) == 3)
        check(
            "a message under 8000 characters but over 8000 bytes is staged and "
            "delivered, not refused by the server",
            arrived and room.items[-1] == {"wide": wide},
            len(room.items),
        )
        room_wire = node_a.wire_channel("room:1")
        check(
            "the two layers issued one LISTEN for room:1 between them",
            calls.count(room_wire) == 1,
            calls.count(room_wire),
        )
    finally:
        listen_mod._db_listen = real
        await node_a.disconnect()
        await node_b.disconnect()
    check(
        "a disconnected layer holds no LISTEN subscription",
        not node_a._subscriptions and not node_b._subscriptions,
        (node_a._subscriptions, node_b._subscriptions),
    )

    def released() -> bool:
        stats = listen_mod.listener_stats(DB_URL)
        return stats is not None and stats.settled and stats.wanted == 0

    check(
        "disconnecting both layers UNLISTENs room:1: the listener holds nothing",
        await _wait_for(released),
        listen_mod.listener_stats(DB_URL),
    )


def test_pg_cross_process() -> None:
    asyncio.run(_pg_cross_process())


def main() -> bool:
    test_churn_leaves_nothing()
    test_held_handle_survives_removal()
    test_concurrent_subscribe_during_removal()
    test_bound_refused_by_name()
    test_history_rules()
    test_history_exactly_once_across_removal()
    test_livequery_publish_takes_no_lock()
    test_livequery_hostile_names()
    test_websocket_handler_leaves_nothing()
    test_pg_churn_listens_follow_lifetime()
    test_pg_cross_process()
    return finish()


if __name__ == "__main__":
    run_main(main)
