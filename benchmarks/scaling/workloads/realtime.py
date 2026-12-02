"""Realtime — one model change delivered to a live query's subscribers.

A ``LiveQuery`` publish is what every saved row of a watched model turns into:
the change goes out on the model's channel and reaches the subscribers whose
filters it matches. A served process holding many WebSocket clients holds many
subscriptions on the same model, each filtered to its own slice (a chat room, a
ticket, an account), and a publish from any worker thread has to find the few
subscriptions it matches among all of them.

``livequery_publish_few_match``  one shared ``LiveQuery`` holding
                                 ``SUBSCRIPTIONS`` subscriptions on one model,
                                 filtered to ``ROOMS`` distinct rooms, so each
                                 change matches ``SUBSCRIPTIONS // ROOMS`` of
                                 them. Every thread delivers its own change for
                                 its own room through the model channel's local
                                 delivery (the step a PostgreSQL NOTIFY from
                                 another process lands on too). The subscriber
                                 callbacks are no-ops: what is measured is
                                 finding the subscribers, not what they do.

``livequery_notify_local``       the publishing side: every thread announces
                                 its own change for its own room through
                                 ``LiveQuery._notify_now`` on an in-memory
                                 layer, so the row reads what finding the
                                 model's channel, publishing on it and running
                                 the model's handlers cost at width.
"""

from collections.abc import Callable

from benchmarks.scaling.registry import ScalingWorkload, register
from benchmarks.scaling.workloads._fixtures import drive_ready_coroutine, own_str
from hyperdjango.channels import InMemoryChannelLayer, Message
from hyperdjango.realtime import LiveQuery, ModelChange

_REALTIME_COVERS = ("hyperdjango/realtime.py", "hyperdjango/channels.py")

#: Subscriptions on the one watched model: enough that visiting every one of
#: them per publish is the dominant cost if the delivery does that.
SUBSCRIPTIONS = 1_000

#: Distinct filter values. Each publish matches ``SUBSCRIPTIONS // ROOMS``.
ROOMS = 500

MODEL = "ChatMessage"


def _discard(_msg: Message) -> None:
    """A subscriber that does nothing: the row measures finding subscribers."""


SHARED_LIVE = LiveQuery(InMemoryChannelLayer())
for _n in range(SUBSCRIPTIONS):
    SHARED_LIVE.watch(MODEL, _discard, filters={"room_id": _n % ROOMS})
SHARED_CHANNEL = SHARED_LIVE._model_channel(MODEL)


def make_livequery_publish_few_match(index: int) -> Callable[[int], None]:
    """Each thread delivers its own change, for its own room."""
    room = index % ROOMS
    msg = Message(
        channel=own_str(f"livequery:{MODEL}"),
        data={
            "type": own_str("model_change"),
            "model_name": own_str(MODEL),
            "action": own_str("create"),
            "pk": 10_000 + index,
            "data": {own_str("room_id"): room, own_str("text"): own_str("hello")},
        },
    )
    deliver = SHARED_CHANNEL._deliver

    def work(_i: int) -> None:
        drive_ready_coroutine(deliver(msg))

    return work


@register
def _livequery_publish_few_match() -> ScalingWorkload:
    return ScalingWorkload(
        name="livequery_publish_few_match",
        area="realtime",
        make_work=make_livequery_publish_few_match,
        description=(
            f"deliver one change to a LiveQuery holding {SUBSCRIPTIONS} filtered "
            f"subscriptions, {SUBSCRIPTIONS // ROOMS} of which match"
        ),
        covers=_REALTIME_COVERS,
    )


# ── The publish side: a change announced from many threads at once ─────────

#: Rooms on the publishing model; one subscription each, so a change matches
#: exactly one subscription and the delivery half stays small beside the
#: publish half this row is about.
PUBLISH_ROOMS = 64

PUBLISH_MODEL = "RoomEvent"

SHARED_PUBLISHER = LiveQuery(InMemoryChannelLayer())
for _n in range(PUBLISH_ROOMS):
    SHARED_PUBLISHER.watch(PUBLISH_MODEL, _discard, filters={"room_id": _n})


def make_livequery_notify_local(index: int) -> Callable[[int], None]:
    """Each thread announces its own change through ``LiveQuery._notify_now``.

    That is the whole local publish: find the model's channel, build the
    change message, publish it (history, subscriber snapshot, delivery, the
    layer's propagate step), then run the model's ``on_change`` handlers. It
    is what every committed save of a watched model costs the thread that
    saved it.
    """
    change = ModelChange(
        model_name=own_str(PUBLISH_MODEL),
        action=own_str("update"),
        pk=20_000 + index,
        data={
            own_str("room_id"): index % PUBLISH_ROOMS,
            own_str("text"): own_str("hi"),
        },
        changed_fields=[own_str("text")],
        timestamp=1.0,
    )
    notify_now = SHARED_PUBLISHER._notify_now

    def work(_i: int) -> None:
        drive_ready_coroutine(notify_now(change))

    return work


@register
def _livequery_notify_local() -> ScalingWorkload:
    return ScalingWorkload(
        name="livequery_notify_local",
        area="realtime",
        make_work=make_livequery_notify_local,
        description=(
            f"announce one model change through a LiveQuery on an in-memory "
            f"layer ({PUBLISH_ROOMS} filtered subscriptions, one matches)"
        ),
        covers=_REALTIME_COVERS,
    )
