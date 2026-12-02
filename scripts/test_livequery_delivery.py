#!/usr/bin/env python3
# hyper-test: unit
"""A LiveQuery change reaches exactly the subscriptions whose filters it matches.

What was wrong. ``LiveQuery.watch(model, filters)`` subscribed a no-op callback
on the model's channel with the filter as its ``filter_fn``, so a watch
delivered nothing at all — the only delivery was the model-level ``on_change``
handlers, which ran for every change regardless of any filter. To actually get
changes, ``/ws/live`` subscribed a SECOND time on the channel with its own copy
of the filter. Every publish then walked every subscription on the channel and
ran every filter (twice per client), so a change matching two clients cost
work proportional to all of them; and nothing bounded how many subscriptions a
client could open or tied them to the connection, so a subscription outlived
any client that did not reach its own cleanup, and a failing subscriber stayed
subscribed and failed again on every publish.

What the fix is. A watch carries its callback. Each model has ONE subscriber
on its channel — an index of that model's subscriptions keyed by their first
filter pair — so a change (published here or arriving from another process
through the layer) touches every unfiltered subscription and one bucket per
indexed field, and compares only the remaining filter pairs of what it finds.
The index is read without a lock; subscribe and unwatch replace its tuples
whole under the LiveQuery lock. ``LiveQuery.connection()`` groups one client's
subscriptions: bounded by ``LIVEQUERY_MAX_SUBSCRIPTIONS_PER_CONNECTION``
(refused by name past it) and unwatched together when the ``with`` block
exits. A subscriber whose callback raises is unwatched. A delete announced
with the row's fields is matched like any change; without them it reaches only
unfiltered subscriptions.

What this proves. Deliveries are exactly the matching subscriptions for
create, update, multi-field filters and deletes with and without data, for a
local publish and for a change delivered through the channel as a remote one
lands; a publish reads the change's fields once per indexed field plus once
per remaining pair of a found candidate — one read among a thousand
subscriptions, where the old shape read a thousand; leaving a connection (by
return or by raise) and a raising callback leave no subscriber behind, on the
LiveQuery or on the channel; the bound is refused by name and frees on
unwatch; a closed connection refuses; bad callbacks and filter values are
refused at watch; and concurrent subscribe/unwatch churn beside concurrent
publishers never costs a stable subscriber a delivery, never delivers a
non-matching change, and leaves only the stable subscriptions behind.

Measured peak RSS: 155 MB (run JSON ``peak_rss_mb``); a few thousand
subscriptions, no database.
"""

import asyncio
import math
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

from hyperdjango.channels import InMemoryChannelLayer, Message
from hyperdjango.realtime import (
    LIVEQUERY_LIMIT_SETTING,
    LiveConnectionClosedError,
    LiveQuery,
    LiveSubscriptionLimitError,
)
from hyperdjango.testkit import check, finish, override_setting, run_main


@dataclass(slots=True)
class _Inbox:
    """What one subscriber received: the pks, in order."""

    pks: list[int | str] = field(default_factory=list)

    def __call__(self, msg: Message) -> None:
        self.pks.append(msg.data["pk"])


class _CountingFields(dict[str, object]):
    """A change's field dict that counts how often a field is read."""

    reads: int = 0

    def get(self, key: str, default: object = None) -> object:
        self.reads += 1
        return dict.get(self, key, default)


def _live() -> LiveQuery:
    return LiveQuery(InMemoryChannelLayer())


def test_filters_honoured() -> None:
    live = _live()
    every, room1, room2, room1x = _Inbox(), _Inbox(), _Inbox(), _Inbox()
    live.watch("Msg", every)
    live.watch("Msg", room1, filters={"room_id": 1})
    live.watch("Msg", room2, filters={"room_id": 2})
    live.watch("Msg", room1x, filters={"room_id": 1, "kind": "x"})
    other = _Inbox()
    live.watch("Other", other)

    asyncio.run(live.notify_create("Msg", 10, {"room_id": 1, "kind": "x"}))
    asyncio.run(live.notify_update("Msg", 11, {"room_id": 1, "kind": "y"}, ["kind"]))
    asyncio.run(live.notify_create("Msg", 12, {"room_id": 3, "kind": "x"}))
    asyncio.run(live.notify_create("Msg", 13, {"kind": "x"}))  # no room_id
    asyncio.run(live.notify_delete("Msg", 14))  # no data
    asyncio.run(live.notify_delete("Msg", 15, {"room_id": 2, "kind": "z"}))

    check(
        "an unfiltered subscription receives every change of its model",
        every.pks == [10, 11, 12, 13, 14, 15],
        repr(every.pks),
    )
    check(
        "room_id=1 receives exactly the room-1 changes",
        room1.pks == [10, 11],
        repr(room1.pks),
    )
    check(
        "room_id=2 receives only the delete of its row (announced with data)",
        room2.pks == [15],
        repr(room2.pks),
    )
    check(
        "a two-field filter receives only the change matching both fields",
        room1x.pks == [10],
        repr(room1x.pks),
    )
    check(
        "a subscription on another model receives nothing",
        other.pks == [],
        repr(other.pks),
    )


def test_remote_delivery_path() -> None:
    """A change delivered through the channel — how a PgChannelLayer NOTIFY
    from another process lands — is routed by the same index."""
    live = _live()
    room5, room6 = _Inbox(), _Inbox()
    live.watch("Msg", room5, filters={"room_id": 5})
    live.watch("Msg", room6, filters={"room_id": 6})
    msg = Message(
        channel="livequery:Msg",
        data={
            "type": "model_change",
            "model_name": "Msg",
            "action": "create",
            "pk": 77,
            "data": {"room_id": 6},
        },
    )
    asyncio.run(live._model_channel("Msg")._deliver(msg))
    check(
        "a remote change reaches only the matching subscription",
        room5.pks == [] and room6.pks == [77],
        f"room5={room5.pks} room6={room6.pks}",
    )


def test_publish_touches_only_matching() -> None:
    live = _live()
    inboxes = [_Inbox() for _ in range(1000)]
    for n, inbox in enumerate(inboxes):
        live.watch("Msg", inbox, filters={"room_id": n % 500})
    fields = _CountingFields(room_id=7, text="hi")
    asyncio.run(live.notify_create("Msg", 1, fields))
    delivered = [n for n, inbox in enumerate(inboxes) if inbox.pks]
    check(
        "1000 subscriptions over 500 rooms: the change reaches exactly its 2",
        delivered == [7, 507],
        repr(delivered),
    )
    check(
        "the change's fields are read once (one indexed field), not per subscription",
        fields.reads == 1,
        f"reads={fields.reads}",
    )

    # Two-field filters: the second field is compared only for the candidates
    # the index found under the first.
    live2 = _live()
    for n in range(1000):
        live2.watch("Msg", _Inbox(), filters={"a_room": n % 500, "b_kind": n % 2})
    fields2 = _CountingFields(a_room=7, b_kind=1)
    asyncio.run(live2.notify_create("Msg", 1, fields2))
    check(
        "two-field filters: 1 index read + 1 read per candidate (2 candidates)",
        fields2.reads == 3,
        f"reads={fields2.reads}",
    )


def test_connection_leaves_nothing() -> None:
    live = _live()
    channel = live._model_channel("Msg")
    inbox = _Inbox()
    with live.connection() as conn:
        conn.watch("Msg", inbox, filters={"room_id": 1})
        conn.watch("Msg", inbox)
        conn.watch("Other", inbox)
        check(
            "a connection's subscriptions are live while it is held",
            live.subscription_count() == 3 and conn.subscription_count() == 3,
        )
    check(
        "leaving the connection block unwatches every subscription",
        live.subscription_count() == 0 and live.watched_models() == [],
        f"count={live.subscription_count()} models={live.watched_models()}",
    )
    check(
        "and leaves no subscriber on the model channel",
        channel.subscriber_count() == 0,
        f"subscribers={channel.subscriber_count()}",
    )
    asyncio.run(live.notify_create("Msg", 1, {"room_id": 1}))
    check("a change after disconnect reaches nobody", inbox.pks == [], repr(inbox.pks))

    try:
        conn.watch("Msg", inbox)
        refused = False
    except LiveConnectionClosedError:
        refused = True
    check("a closed connection refuses a new watch", refused)

    # The socket handler raising mid-serve is the same exit.
    try:
        with live.connection() as conn2:
            conn2.watch("Msg", inbox, filters={"room_id": 2})
            raise ConnectionResetError("peer went away")
    except ConnectionResetError:
        pass
    check(
        "a raise inside the connection block also unwatches",
        live.subscription_count() == 0 and channel.subscriber_count() == 0,
    )

    keep = _Inbox()
    live.watch("Msg", keep)
    with live.connection() as conn3:
        sid = conn3.watch("Msg", inbox)
        check(
            "a connection unwatches only what it holds",
            conn3.unwatch("not-its-own") is False and conn3.unwatch(sid) is True,
        )
    check(
        "a subscription outside the connection survives it",
        live.subscription_count() == 1,
    )


def test_unwatch_on_callback_error() -> None:
    live = _live()
    good = _Inbox()
    calls: list[int] = []

    def broken(msg: Message) -> None:
        calls.append(msg.data["pk"])
        raise RuntimeError("socket is gone")

    live.watch("Msg", broken, filters={"room_id": 1})
    live.watch("Msg", good, filters={"room_id": 1})
    asyncio.run(live.notify_create("Msg", 1, {"room_id": 1}))
    check(
        "a raising subscriber does not stop delivery to the others",
        good.pks == [1],
        repr(good.pks),
    )
    check("the raising subscriber is unwatched", live.subscription_count() == 1)
    asyncio.run(live.notify_create("Msg", 2, {"room_id": 1}))
    check(
        "and is not called again",
        calls == [1] and good.pks == [1, 2],
        f"calls={calls} good={good.pks}",
    )


def test_bound_refused_by_name() -> None:
    live = _live()
    with override_setting(LIVEQUERY_LIMIT_SETTING, 3):
        conn = live.connection()
    ids = [conn.watch("Msg", _Inbox(), filters={"room_id": n}) for n in range(3)]
    try:
        conn.watch("Msg", _Inbox())
        message = ""
    except LiveSubscriptionLimitError as err:
        message = str(err)
    check(
        "the fourth subscription is refused, naming the setting",
        LIVEQUERY_LIMIT_SETTING in message and "3" in message,
        message,
    )
    check(
        "the refusal registers nothing",
        live.subscription_count() == 3 and conn.subscription_count() == 3,
    )
    conn.unwatch(ids[0])
    conn.watch("Msg", _Inbox())
    check("unwatching frees a place", conn.subscription_count() == 3)
    conn.close()
    check("close removes them all", live.subscription_count() == 0)


def test_bad_arguments_refused() -> None:
    live = _live()

    async def coroutine_callback(msg: Message) -> None:
        return None

    cases: list[tuple[str, Callable[[], str], type[Exception]]] = [
        (
            "a coroutine callback",
            lambda: live.watch("Msg", coroutine_callback),
            TypeError,
        ),
        ("a missing callback", lambda: live.watch("Msg", None), TypeError),
        (
            "a list filter value",
            lambda: live.watch("Msg", _Inbox(), filters={"room_id": [1, 2]}),
            TypeError,
        ),
        (
            "a NaN filter value",
            lambda: live.watch("Msg", _Inbox(), filters={"score": math.nan}),
            ValueError,
        ),
    ]
    for label, call, expected in cases:
        try:
            call()
            raised: type[Exception] | None = None
        except (TypeError, ValueError) as err:
            raised = type(err)
        check(f"{label} is refused at watch", raised is expected, repr(raised))
    check("nothing refused was registered", live.subscription_count() == 0)

    # An unhashable field value in a change equals no scalar filter; it does
    # not break delivery to the unfiltered subscribers.
    every, room = _Inbox(), _Inbox()
    live.watch("Msg", every)
    live.watch("Msg", room, filters={"room_id": 1})
    asyncio.run(live.notify_create("Msg", 1, {"room_id": [1]}))
    check(
        "a change with an unhashable field reaches only the unfiltered",
        every.pks == [1] and room.pks == [],
        f"every={every.pks} room={room.pks}",
    )


# ── Concurrency ──────────────────────────────────────────────────────────────

ROOMS = 16
PUBLISHERS = 4
PUBLISHES_PER_THREAD = 400
CHURNERS = 8
CHURN_ROUNDS = 300


@dataclass(slots=True)
class _RoomInbox:
    """A stable subscriber that records its deliveries and any wrong room."""

    room: int
    count: int = 0
    wrong: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def __call__(self, msg: Message) -> None:
        with self.lock:
            if msg.data["data"]["room_id"] == self.room:
                self.count += 1
            else:
                self.wrong += 1


def test_concurrent_subscribe_unsubscribe_publish() -> None:
    live = _live()
    stable = [_RoomInbox(room=r) for r in range(ROOMS)]
    for inbox in stable:
        live.watch("Msg", inbox, filters={"room_id": inbox.room})
    errors: list[BaseException] = []
    start = threading.Barrier(PUBLISHERS + CHURNERS)

    def publisher(index: int) -> None:
        async def go() -> None:
            for n in range(PUBLISHES_PER_THREAD):
                room = (index * PUBLISHES_PER_THREAD + n) % ROOMS
                await live.notify_create("Msg", n, {"room_id": room})

        try:
            start.wait()
            asyncio.run(go())
        # blind-except: a thread has no caller; the "no thread raised" check reports it.
        except BaseException as err:
            errors.append(err)

    def churner(index: int) -> None:
        try:
            start.wait()
            for n in range(CHURN_ROUNDS):
                with live.connection() as conn:
                    conn.watch(
                        "Msg", _Inbox(), filters={"room_id": (index + n) % ROOMS}
                    )
                    conn.watch("Msg", _Inbox(), filters={"room_id": 1000 + n})
                    if n % 3 == 0:
                        conn.watch("Msg", _Inbox())
                    if n % 5 == 0:
                        conn.watch("Churn", _Inbox())
        # blind-except: a thread has no caller; the "no thread raised" check reports it.
        except BaseException as err:
            errors.append(err)

    threads = [
        threading.Thread(target=publisher, args=(i,)) for i in range(PUBLISHERS)
    ] + [threading.Thread(target=churner, args=(i,)) for i in range(CHURNERS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    check("no thread raised", not errors, repr(errors[:3]))
    total = PUBLISHERS * PUBLISHES_PER_THREAD
    per_room = total // ROOMS
    check(
        "every stable subscriber received every change for its room under churn",
        all(inbox.count == per_room for inbox in stable),
        repr([inbox.count for inbox in stable]),
    )
    check(
        "no stable subscriber ever received another room's change",
        all(inbox.wrong == 0 for inbox in stable),
        repr([inbox.wrong for inbox in stable]),
    )
    check(
        "only the stable subscriptions remain after the churn",
        live.subscription_count() == ROOMS and live.watched_models() == ["Msg"],
        f"count={live.subscription_count()} models={live.watched_models()}",
    )
    check(
        "the churned model's channel has no subscriber left",
        live._model_channel("Churn").subscriber_count() == 0,
    )
    for inbox in stable:
        inbox.count = 0
    for room in range(ROOMS):
        asyncio.run(live.notify_create("Msg", room, {"room_id": room}))
    check(
        "after the churn each room's change reaches exactly its subscriber once",
        all(inbox.count == 1 and inbox.wrong == 0 for inbox in stable),
        repr([(inbox.count, inbox.wrong) for inbox in stable]),
    )


def main() -> bool:
    test_filters_honoured()
    test_remote_delivery_path()
    test_publish_touches_only_matching()
    test_connection_leaves_nothing()
    test_unwatch_on_callback_error()
    test_bound_refused_by_name()
    test_bad_arguments_refused()
    test_concurrent_subscribe_unsubscribe_publish()
    return finish()


if __name__ == "__main__":
    run_main(main)
