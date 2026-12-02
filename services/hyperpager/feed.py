"""HyperPager's change records to a HyperManager hub (plan row C3).

Every transition on the bus (``services.hyperpager.bus``) is also a
metadata-only change record (platform ``hyperdjango.changefeed``), so another
service can subscribe to what HyperPager does without polling it:

* the subject is ``pager/<org_id>/<subject>/<id>`` (``pager/7/incident/42``)
  and the kind the transition's (``triggered``, ``acknowledged``,
  ``resolved``, ``paged``, ``stopped``) — a hub grant on ``pager/<org_id>/``
  gives a subscriber one organization, its every subject;
* the metadata is ids and state only — the transition's id and sequence, the
  service, the urgency when there is one — never a summary or a payload a
  source sent: a subscriber re-reads the incident from HyperPager's API,
  which answers only those the caller may see;
* the record is a row of the platform's ordered outbox, written in the
  transition's transaction (it commits with the move or not at all), posted
  in the order written — one incident's moves are written under its lock, so
  a subscriber sees them in commit order — its dedupe key the transition's
  id: a re-posted record is the same event to the hub.

With no hub configured (``HYPERPAGER_MANAGER_URL`` empty) the sink writes
nothing.
"""

from hyperdjango.changefeed import install_changefeed, publish
from hyperdjango.database import Database
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.serviceclient import ServiceClient
from hyperdjango.types import JSONObject
from services.hyperpager.bus import Sink, Transition, register_sink

PREFIX = "pager"


def subject_of(transition: Transition) -> str:
    """``pager/<org_id>/<subject>/<id>`` — what a hub grant names."""
    return (
        f"{PREFIX}/{transition.org_id}/{transition.subject.value}/"
        f"{transition.subject_id}"
    )


def org_prefix(org_id: int) -> str:
    """The hub prefix covering one organization's records."""
    return f"{PREFIX}/{org_id}/"


def metadata_of(transition: Transition) -> JSONObject:
    """The record's metadata: ids and state, never content."""
    metadata: JSONObject = {
        "id": transition.event_id,
        "seq": transition.seq,
        "service_id": transition.service_id,
    }
    urgency = transition.data.get("urgency")
    if urgency is not None:
        metadata["urgency"] = urgency
    if transition.origin:
        # The chain an automation calls back with (+ this id) — row C18.
        metadata["origin"] = list(transition.origin)
    return metadata


async def _deliver(transition: Transition, db: Database) -> None:
    await publish(
        subject_of(transition),
        transition.kind,
        metadata_of(transition),
        dedupe_key=transition.event_id,
        db=db,
    )


def install(queue: JobQueue, *, manager_url: str, manager_token: str) -> None:
    """Post every transition's record to the hub at ``manager_url`` on
    ``queue`` (none: nothing is posted)."""
    client = ServiceClient(manager_url, token=manager_token) if manager_url else None
    install_changefeed(queue, client=client)
    register_sink(Sink("changefeed", _deliver))


__all__ = ["PREFIX", "install", "metadata_of", "org_prefix", "subject_of"]
