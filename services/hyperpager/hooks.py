"""HyperPager's outbound webhooks (plan row C2).

Every transition on the bus (``services.hyperpager.bus``) is a signed
webhook event (platform ``hyperdjango.webhooks``) to each of the
organization's endpoints that wants it:

* one event type per transition — ``pager.alert.triggered`` …
  ``pager.escalation.stopped`` (:data:`EVENT_TYPES`);
* the body's ``data`` is the bus's versioned envelope, with the fields an
  endpoint may FILTER on at its top level: ``service_id`` and ``urgency``
  (an alert's or an escalation's urgency is absent: it matches no urgency
  filter);
* the delivery is written in the transition's transaction, its id the
  transition's (``Transition.event_id``): a transition is delivered once
  per endpoint, however often anything is retried — the platform's outbox
  sends it at least once, signed, with backoff and a dead letter;
* endpoints are owned by ``EntityRef("org", <id>)``: an organization reaches
  only its own.
"""

from hyperdjango.audit import EntityRef
from hyperdjango.database import Database
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.types import JSONObject
from hyperdjango.webhooks import (
    WebhookEvent,
    WebhookEventType,
    emit,
    emit_many,
    install_webhooks,
    register_event_type,
)
from services.hyperpager.bus import Sink, Transition, register_sink

EVENT_TYPES: tuple[WebhookEventType, ...] = (
    WebhookEventType("pager.alert.triggered", "An alert opened"),
    WebhookEventType(
        "pager.alert.acknowledged", "An alert was acknowledged by its source"
    ),
    WebhookEventType("pager.alert.resolved", "An alert was resolved by its source"),
    WebhookEventType(
        "pager.incident.triggered", "An incident opened or triggered again"
    ),
    WebhookEventType("pager.incident.acknowledged", "An incident was acknowledged"),
    WebhookEventType("pager.incident.resolved", "An incident was resolved"),
    WebhookEventType("pager.escalation.paged", "An escalation step paged its people"),
    WebhookEventType("pager.escalation.stopped", "An incident's escalation stopped"),
)
EVENT_NAMES: frozenset[str] = frozenset(t.name for t in EVENT_TYPES)

for _event_type in EVENT_TYPES:
    register_event_type(_event_type)
del _event_type


def org_owner(org_id: int) -> EntityRef:
    """Who an organization's webhook endpoints belong to."""
    return EntityRef("org", org_id)


def payload(transition: Transition) -> JSONObject:
    """The webhook ``data``: the bus envelope, with the filterable fields at
    its top level."""
    envelope = transition.to_json()
    urgency = transition.data.get("urgency")
    if urgency is not None:
        envelope["urgency"] = urgency
    return envelope


async def _deliver(transition: Transition, db: Database) -> None:
    await emit(
        org_owner(transition.org_id),
        transition.event_type,
        payload(transition),
        event_id=transition.event_id,
        db=db,
    )


async def _deliver_many(transitions: tuple[Transition, ...], db: Database) -> None:
    """An intake's transitions, all of them in one statement (bus.batched)."""
    await emit_many(
        [
            WebhookEvent(
                org_owner(t.org_id), t.event_type, payload(t), event_id=t.event_id
            )
            for t in transitions
        ],
        db=db,
    )


def install(queue: JobQueue) -> None:
    """Send the organizations' webhooks on ``queue``, from every transition."""
    install_webhooks(queue)
    register_sink(Sink("webhooks", _deliver, deliver_many=_deliver_many))


__all__ = ["EVENT_NAMES", "EVENT_TYPES", "install", "org_owner", "payload"]
