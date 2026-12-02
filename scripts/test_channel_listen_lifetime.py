#!/usr/bin/env python3
"""A PgChannelLayer LISTENs only on its live channels, and UNLISTENs at removal.

What was wrong. The native LISTEN listener had no UNLISTEN, so a
``PgChannelLayer`` could not follow channel lifetime with a LISTEN per channel;
it NOTIFYed every message of every channel on one bus channel and LISTENed on
that. Every process then received every message published anywhere on the
database, decoded it, and dropped the ones for channels it had no subscriber
on: the work of a node grew with the whole cluster's traffic rather than its
own, and PostgreSQL could not filter for it. The native LISTEN writer sized
its buffer for a 63-byte name and wrote whatever name it was handed into it.

What the fix is. ``_db_unlisten`` releases a channel: registrants only record
what they want and queue it, and the listener thread — the one writer of the
wire and the one remover of entries — settles the queue against what it has
written, so a release racing a re-registration ends in the state asked for
last, and a callback is released by that thread after its last call. A
``PgChannelLayer`` LISTENs on ``wire_channel_name(pg_channel, name, schema)``
(the schema its URL names: NOTIFY channels are the database's) when a
channel becomes live and UNLISTENs when it is removed; layers in one process
on one database and bus share a LISTEN by count. Channel names past 63 bytes
are refused natively by name, and the writer sizes its buffer from the name.

What this proves. A 64-byte or empty channel name is refused by name and a
63-byte name of nothing but quotes is LISTENed and delivered; after
``_db_unlisten`` settles, a NOTIFY on the channel is never delivered while one
sent after it on a channel still listened is (PostgreSQL filtered it — the
listener's own LISTEN list, read back from ``listener_stats``, no longer holds
it); a released callback is freed, and a re-registration racing a release
keeps exactly one callback and frees the other; eight threads toggling
LISTEN/UNLISTEN on shared names while NOTIFYs arrive end with exactly the
names asked for last LISTENed, delivered, and every other callback freed; a
layer node is routed only the channels it has subscribers on, never another
channel published on the same database, and stops receiving one when its last
subscriber leaves; and every wire name is a PostgreSQL identifier whatever the
channel name.

Measured peak RSS: 81 MB (run JSON ``peak_rss_mb``).

# hyper-test: db_isolated
"""

import asyncio
import gc
import os
import threading
import weakref
from dataclasses import dataclass, field

from hyperdjango._hyperdjango_native import _db_listen, _db_unlisten

import hyperdjango.channels as channels_mod
from hyperdjango.channels import (
    Message,
    PgChannelLayer,
    wire_channel_name,
)
from hyperdjango.database import Database
from hyperdjango.listen import listener_stats
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    run_main,
    wait_until,
)

DB_URL = isolated_database_url()

#: NOTIFY channels are database-wide, and other files in the run share the
#: database under other schemas: every name here carries this process's id.
TAG = f"chll{os.getpid()}"

#: How long a listener may take to settle a change: its read timeout is 250 ms.
SETTLE_S = 10.0

#: Threads and iterations of the concurrent LISTEN/UNLISTEN test.
TOGGLE_THREADS = 8
TOGGLE_ITERATIONS = 300


def _url(section: str) -> str:
    """``DB_URL`` with its own application_name: a listener of its own."""
    sep = "&" if "?" in DB_URL else "?"
    return f"{DB_URL}{sep}application_name={TAG}_{section}"


@dataclass(slots=True)
class _Recorder:
    """A listener callback recording every (channel, payload) it is handed."""

    got: list[tuple[str, str]] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def __call__(self, channel: str, payload: str) -> None:
        with self.lock:
            self.got.append((channel, payload))

    def payloads(self, channel: str) -> list[str]:
        with self.lock:
            return [p for c, p in self.got if c == channel]


def _settled(url: str, wanted: int) -> bool:
    stats = listener_stats(url)
    return stats is not None and stats.settled and stats.wanted == wanted


def _wait_settled(url: str, wanted: int, what: str) -> bool:
    try:
        wait_until(lambda: _settled(url, wanted), SETTLE_S, desc=what)
    except TimeoutError:
        return False
    return True


def _wait_for(pred, what: str) -> bool:
    try:
        wait_until(pred, SETTLE_S, desc=what)
    except TimeoutError:
        return False
    return True


async def _notify(db: Database, channel: str, payload: str) -> None:
    await db.execute("SELECT pg_notify($1, $2)", channel, payload)


def _refused(fn) -> str:
    try:
        fn()
    except ValueError as err:
        return str(err)
    return ""


# ── The native listener ──────────────────────────────────────────────────────


async def _names_refused_and_quoted() -> None:
    url = _url("names")
    rec = _Recorder()
    over = _refused(lambda: _db_listen(url, "x" * 64, rec))
    check("a 64-byte channel name is refused by name", "63" in over, over)
    check(
        "an empty channel name is refused",
        _refused(lambda: _db_listen(url, "", rec)) != "",
    )
    check(
        "UNLISTEN refuses a 64-byte name the same way",
        "63" in _refused(lambda: _db_unlisten(url, "y" * 64)),
    )
    quotes = '"' * 63
    _db_listen(url, quotes, rec)
    check(
        "a 63-byte name of quotes is LISTENed", _wait_settled(url, 1, "quotes listened")
    )
    db = Database(DB_URL)
    await db.connect()
    try:
        await _notify(db, quotes, "q")
        check(
            "and a NOTIFY on it is delivered (the name was quoted whole)",
            _wait_for(lambda: rec.payloads(quotes) == ["q"], "quoted delivery"),
            rec.got,
        )
    finally:
        await db.disconnect()
    check("releasing it answers True", _db_unlisten(url, quotes) is True)
    check("the listener holds nothing after", _wait_settled(url, 0, "quotes released"))


async def _server_filters_released_channel() -> None:
    url = _url("filter")
    rec = _Recorder()
    gone, kept = f"{TAG}_gone", f"{TAG}_kept"
    _db_listen(url, gone, rec)
    _db_listen(url, kept, rec)
    check("two channels LISTENed", _wait_settled(url, 2, "two listened"))
    db = Database(DB_URL)
    await db.connect()
    try:
        await _notify(db, gone, "before")
        check(
            "a listened channel is delivered",
            _wait_for(lambda: rec.payloads(gone) == ["before"], "before"),
        )
        check(
            "_db_unlisten answers True for a listened channel",
            _db_unlisten(url, gone) is True,
        )
        check("and False once it is released", _db_unlisten(url, gone) is False)
        check("the listener settles on one channel", _wait_settled(url, 1, "one left"))
        stats = listener_stats(url)
        check(
            "its LISTEN list no longer holds the released channel, and the "
            "server has read the UNLISTEN",
            stats is not None
            and stats.on_wire == 1
            and stats.unlistens_sent == 1
            and stats.unanswered == 0,
            stats,
        )
        await _notify(db, gone, "after")
        await _notify(db, kept, "marker")
        # Notifications from one session arrive in commit order: once the
        # marker is here, a delivery of "after" would have been too.
        check(
            "a later NOTIFY on the kept channel arrives",
            _wait_for(lambda: rec.payloads(kept) == ["marker"], "marker"),
        )
        check(
            "a NOTIFY on the released channel never arrives: PostgreSQL no "
            "longer sends it to this listener",
            rec.payloads(gone) == ["before"],
            rec.got,
        )
    finally:
        await db.disconnect()
    _db_unlisten(url, kept)
    check("released everything", _wait_settled(url, 0, "filter released"))


@dataclass(slots=True, weakref_slot=True)
class _Callback:
    """A callable whose lifetime a weak reference can watch."""

    got: list[str] = field(default_factory=list)

    def __call__(self, _channel: str, payload: str) -> None:
        self.got.append(payload)


async def _callback_lifetime() -> None:
    url = _url("callbacks")
    name = f"{TAG}_cb"
    cb = _Callback()
    ref = weakref.ref(cb)
    _db_listen(url, name, cb)
    del cb
    check("the listener holds the callback it was given", ref() is not None)
    check("listened", _wait_settled(url, 1, "cb listened"))
    _db_unlisten(url, name)
    check("released", _wait_settled(url, 0, "cb released"))
    check(
        "the listener thread frees a released channel's callback",
        _wait_for(lambda: gc.collect() >= 0 and ref() is None, "callback freed"),
    )

    first, second = _Callback(), _Callback()
    first_ref, second_ref = weakref.ref(first), weakref.ref(second)
    _db_listen(url, name, first)
    _db_unlisten(url, name)
    _db_listen(url, name, second)
    del first, second
    check("the re-registration is listened", _wait_settled(url, 1, "re-listened"))
    alive = [r() for r in (first_ref, second_ref) if r() is not None]
    check(
        "a re-registration racing a release keeps exactly one callback and "
        "frees the other",
        _wait_for(
            lambda: (
                gc.collect() >= 0
                and sum(r() is not None for r in (first_ref, second_ref)) == 1
            ),
            "one callback kept",
        ),
        len(alive),
    )
    db = Database(DB_URL)
    await db.connect()
    try:
        await _notify(db, name, "once")
        keeper = first_ref() or second_ref()
        check(
            "and the one kept receives the channel's NOTIFY, once",
            keeper is not None
            and _wait_for(
                lambda held=keeper: held.got == ["once"], "kept callback delivery"
            ),
        )
        del keeper
    finally:
        await db.disconnect()
    _db_unlisten(url, name)
    check("released at the end", _wait_settled(url, 0, "cb end"))


async def _concurrent_toggle() -> None:
    url = _url("toggle")
    names = [f"{TAG}_t{n}" for n in range(4)]
    sentinel = f"{TAG}_tsentinel"
    marker = _Recorder()
    _db_listen(url, sentinel, marker)
    refs: list[weakref.ref[_Callback]] = []
    refs_lock = threading.Lock()
    finals: list[_Callback] = []
    stop = threading.Event()
    barrier = threading.Barrier(TOGGLE_THREADS)

    def toggler(index: int) -> None:
        for i in range(TOGGLE_ITERATIONS):
            name = names[(index + i) % len(names)]
            cb = _Callback()
            with refs_lock:
                refs.append(weakref.ref(cb))
            _db_listen(url, name, cb)
            _db_unlisten(url, name)
        barrier.wait()
        # Every thread asks for the same last state: 0 and 1 listened,
        # 2 and 3 released.
        for name in names[:2]:
            cb = _Callback()
            with refs_lock:
                refs.append(weakref.ref(cb))
            _db_listen(url, name, cb)
        for name in names[2:]:
            _db_unlisten(url, name)

    db = Database(DB_URL)
    await db.connect()

    async def publisher() -> None:
        n = 0
        while not stop.is_set():
            await _notify(db, names[n % len(names)], f"churn{n}")
            n += 1
            await asyncio.sleep(0)

    try:
        pub = asyncio.create_task(publisher())
        threads = [
            threading.Thread(target=toggler, args=(i,)) for i in range(TOGGLE_THREADS)
        ]
        for t in threads:
            t.start()
        while any(t.is_alive() for t in threads):
            await asyncio.sleep(0.01)
        stop.set()
        await pub
        check(
            "after the churn exactly the last-asked names are LISTENed",
            await asyncio.to_thread(_wait_settled, url, 3, "toggle settled"),
            listener_stats(url),
        )
        gc.collect()
        live = [r() for r in refs if r() is not None]
        check(
            "one callback lives per listened name; every other was freed",
            await asyncio.to_thread(
                _wait_for,
                lambda: gc.collect() >= 0 and sum(r() is not None for r in refs) == 2,
                "toggle callbacks freed",
            ),
            len(live),
        )
        del live
        finals.extend(cb for cb in (r() for r in refs) if cb is not None)
        for name in names:
            await _notify(db, name, f"final-{name}")
        await _notify(db, sentinel, "done")
        await asyncio.to_thread(
            _wait_for, lambda: marker.payloads(sentinel) == ["done"], "toggle marker"
        )
        delivered = sorted(p for cb in finals for p in cb.got if p.startswith("final-"))
        check(
            "a NOTIFY reaches the two listened names once each and never the "
            "two released",
            delivered == sorted(f"final-{n}" for n in names[:2]),
            delivered,
        )
    finally:
        await db.disconnect()
    finals.clear()
    for name in (*names, sentinel):
        _db_unlisten(url, name)
    check("released at the end", _wait_settled(url, 0, "toggle end"))


def test_native_listener() -> None:
    asyncio.run(_names_refused_and_quoted())
    asyncio.run(_server_filters_released_channel())
    asyncio.run(_callback_lifetime())
    asyncio.run(_concurrent_toggle())


# ── The layer ────────────────────────────────────────────────────────────────


async def _layer_routed_only_its_channels() -> None:
    url = _url("layer")
    bus = f"{TAG}_bus"
    routed: list[str] = []
    real_unwrap = channels_mod._unwrap_payload

    def counting(payload: str | bytes) -> channels_mod._Envelope:
        envelope = real_unwrap(payload)
        routed.append(envelope.channel)
        return envelope

    channels_mod._unwrap_payload = counting
    node = PgChannelLayer(database_url=url, pg_channel=bus)
    publisher = PgChannelLayer(database_url=url, pg_channel=bus)
    await node.connect()
    await publisher.connect()
    got: list[object] = []

    def inbox(msg: Message) -> None:
        got.append(msg.data)

    try:
        room = node.channel("room:a")
        sub = room.subscribe(inbox)
        node.channel("sentinel").subscribe(inbox)
        check(
            "the node LISTENs on its two live channels",
            await asyncio.to_thread(_wait_settled, url, 2, "node listened"),
        )
        await publisher.channel("room:b").publish({"to": "nobody"})
        await publisher.channel("room:a").publish({"to": "a"})
        await publisher.channel("sentinel").publish({"s": 1})
        await asyncio.to_thread(_wait_for, lambda: {"s": 1} in got, "first sentinel")
        check(
            "the node is routed its live channels and never room:b, which "
            "nobody here subscribes to",
            sorted(routed) == ["room:a", "sentinel"],
            routed,
        )
        check("and delivers room:a", got[:2] == [{"to": "a"}, {"s": 1}], got)
        room.unsubscribe(sub)
        check(
            "the last subscriber leaving UNLISTENs room:a",
            await asyncio.to_thread(_wait_settled, url, 1, "room released"),
        )
        await publisher.channel("room:a").publish({"to": "a again"})
        await publisher.channel("sentinel").publish({"s": 2})
        await asyncio.to_thread(_wait_for, lambda: {"s": 2} in got, "second sentinel")
        check(
            "a publish on room:a after its release never reaches the node",
            routed.count("room:a") == 1 and {"to": "a again"} not in got,
            routed,
        )
    finally:
        channels_mod._unwrap_payload = real_unwrap
        await node.disconnect()
        await publisher.disconnect()
    check(
        "disconnecting releases the node's LISTENs",
        await asyncio.to_thread(_wait_settled, url, 0, "layer end"),
    )


def test_layer() -> None:
    asyncio.run(_layer_routed_only_its_channels())


def test_wire_names() -> None:
    hostile = [
        "",
        "x" * 10_000,
        '"' * 500,
        "\0nul\0",
        "\udcff lone surrogate",
        "ünïcode/" * 100,
        "Room 1",
        "room 1",
    ]
    wires = [wire_channel_name("hyper_channels", n) for n in hostile]
    check(
        "every wire name is a PostgreSQL identifier (1-63 bytes) whatever the name",
        all(0 < len(w.encode()) <= 63 for w in wires),
        [len(w) for w in wires],
    )
    check("names differing only in case stay distinct", wires[-1] != wires[-2])
    check(
        "the same name on another bus is another wire channel",
        wire_channel_name("bus_a", "x") != wire_channel_name("bus_b", "x"),
    )
    check(
        "a wire name is the same every time",
        wire_channel_name("hyper_channels", "x")
        == wire_channel_name("hyper_channels", "x"),
    )
    long_bus = "b" * 63
    check(
        "a 63-byte bus still yields a 63-byte-or-shorter wire name",
        len(wire_channel_name(long_bus, "x")) <= 63,
    )
    # NOTIFY channels belong to the database: two applications in two
    # schemas of one database name their channels alike (organization 1's
    # dashboard channel in each), so the schema is part of the wire name.
    # db-url-fixture: never dialed; only the wire names these URLs give are read.
    url_a = "postgresql://h/db?options=-csearch_path%3Dapp_a"
    # db-url-fixture: never dialed (as above).
    url_b = "postgresql://h/db?options=-csearch_path%3Dapp_b"
    # db-url-fixture: never dialed (as above).
    url_bare = "postgresql://h/db"
    in_a = PgChannelLayer(database_url=url_a).wire_channel("pager.live.1")
    in_b = PgChannelLayer(database_url=url_b).wire_channel("pager.live.1")
    bare = PgChannelLayer(database_url=url_bare).wire_channel("pager.live.1")
    check(
        "layers in different schemas of one database never share a wire channel "
        "(nor with the server-default schema's)",
        len({in_a, in_b, bare}) == 3 and all(len(w) <= 63 for w in (in_a, in_b)),
        (in_a, in_b, bare),
    )


def main() -> bool:
    test_wire_names()
    test_native_listener()
    test_layer()
    return finish()


if __name__ == "__main__":
    run_main(main)
