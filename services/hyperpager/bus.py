"""The transition bus: every move HyperPager makes, as one typed event
(plan row C1, §9).

Every transition of an ALERT (its status moved by an event), an INCIDENT
(one ``IncidentTransition`` row) or an ESCALATION (a step paged, a run
stopped) is published here as one :class:`Transition`, in the transaction
that made it, to every registered :class:`Sink` — webhooks (C2), the
change hub (C3), live views (D1). A sink must WRITE in that transaction (an
outbox row, a job row): it then commits with the move or not at all,
and an after-commit effect a crash would lose is never the record.

An event's id is a pure function of what moved and its sequence
(:attr:`Transition.event_id`): an incident's transition ``seq``, the event
that moved an alert, an escalation's step. A move is published once; a sink
that is handed the same id again (a retried delivery) recognises it, so
nothing fires twice. ``schema`` versions the shape (:data:`SCHEMA_VERSION`):
a field is added in a new version, never repurposed.

A transition carries its ORIGIN (row C18, I15): the chain of moves that led
to the event that caused it, oldest first — what an automation that calls
back sent in ``Hyper-Origin`` (``events.ORIGIN_HEADER``). Everything
published while :func:`caused_by` is open carries that chain; a person's
verb or a deadline publishes none (a person breaks a chain). An automation
receiving a transition calls back with ``origin + [id]``, so the chain grows
by one per round trip and the intake's hop bound ends any loop.
"""

from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime

from hyperdjango.audit import Actor
from hyperdjango.database import Database
from hyperdjango.enums import Enum
from hyperdjango.extensions import Registry
from hyperdjango.immortal import pin_class
from hyperdjango.immortal_compat import immortal
from hyperdjango.orgs import require_org_id
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.types import JSONObject, JSONValue

SCHEMA_VERSION = 2
"""The shape of :meth:`Transition.to_json`; raised when a field is added
(2: ``origin``)."""


class Subject(Enum):
    ALERT = "alert"
    INCIDENT = "incident"
    ESCALATION = "escalation"


@dataclass(frozen=True, slots=True)
class Transition:
    """One move: ``subject`` ``subject_id`` went ``kind`` (``triggered``,
    ``acknowledged``, ``paged`` …) as its ``seq``-th, at ``at``, by
    ``actor``, in organization ``org_id``, on service ``service_id``.
    ``data`` is what a subscriber decides on (urgency, the previous status,
    the level) — ids and states, never a payload a source sent."""

    subject: Subject
    subject_id: int
    seq: int
    kind: str
    at: datetime
    actor: Actor
    org_id: int
    service_id: int
    data: JSONObject = field(default_factory=dict)
    origin: tuple[str, ...] = ()
    """The moves that led to the event that caused this one, oldest first
    (empty: a source or a person caused it)."""

    @property
    def event_type(self) -> str:
        """``pager.<subject>.<kind>`` — what a subscription names."""
        return f"pager.{self.subject.value}.{self.kind}"

    @property
    def event_id(self) -> str:
        """The move's identity: ``pager.<subject>.<id>.<seq>`` (an
        escalation's step is paged and stopped at one seq, so its kind is
        part of it)."""
        if self.subject is Subject.ESCALATION:
            return f"pager.escalation.{self.subject_id}.{self.seq}.{self.kind}"
        return f"pager.{self.subject.value}.{self.subject_id}.{self.seq}"

    def to_json(self) -> JSONObject:
        """The versioned envelope every sink sends."""
        return {
            "schema": SCHEMA_VERSION,
            "id": self.event_id,
            "type": self.event_type,
            "org_id": self.org_id,
            "service_id": self.service_id,
            "subject": {"kind": self.subject.value, "id": self.subject_id},
            "seq": self.seq,
            "at": self.at.isoformat(),
            "actor": {"id": self.actor.id, "via": self.actor.via.value},
            "data": self.data,
            "origin": list(self.origin),
        }


@dataclass(frozen=True, slots=True)
class Sink:
    """Where transitions go: ``deliver`` writes the transition's effect in
    the caller's transaction (``db``); ``subjects`` limits it to those
    subjects (empty: all)."""

    name: str
    deliver: Callable[[Transition, Database], Awaitable[None]]
    subjects: frozenset[Subject] = frozenset()
    deliver_many: (
        Callable[[tuple[Transition, ...], Database], Awaitable[None]] | None
    ) = None
    """Inside :func:`batched`, the scope's transitions in one call at its end
    (still in the transaction) instead of ``deliver`` per transition — one
    write for many."""


@dataclass(slots=True)
class _Batch:
    db: Database
    pending: dict[str, list[Transition]] = field(default_factory=dict)


# Pinned: every publish reads it by name from every thread (the platform's
# ContextVar rule, gate contextvar_pinned).
_origin: ContextVar[tuple[str, ...]] = immortal(
    ContextVar("pager_transition_origin", default=())
)


@contextmanager
def caused_by(origin: tuple[str, ...]) -> Iterator[None]:
    """Every transition published inside carries ``origin`` (an event's
    chain, for the moves that event makes)."""
    token = _origin.set(origin)
    try:
        yield
    finally:
        _origin.reset(token)


_SINKS: Registry[str, Sink] = Registry(subject="transition sink", call="register_sink")

_published_total = _tel_metrics.CounterVec(
    "hyperdjango_pager_transitions_total",
    "Transitions published on the bus, by subject.",
    label_names=("subject",),
)


def register_sink(sink: Sink, *, replace: bool = False) -> Sink:
    """Make ``sink`` receive every transition published from now on."""
    return _SINKS.register(sink.name, sink, replace=replace)


def unregister_sink(name: str) -> None:
    """Stop ``name`` receiving transitions (a test's recording sink)."""
    _SINKS.unregister(name)


def sinks() -> tuple[Sink, ...]:
    return tuple(_SINKS.snapshot().values())


async def publish(transition: Transition, db: Database) -> None:
    """Hand ``transition`` to every sink, in ``db``'s open transaction."""
    assert transition.org_id == require_org_id(), "a transition is its organization's"
    origin = _origin.get()
    if origin and not transition.origin:
        transition = replace(transition, origin=origin)
    _published_total.inc_tuple((transition.subject.value,))
    batch = _batch.get()
    for sink in _SINKS.snapshot().values():
        if sink.subjects and transition.subject not in sink.subjects:
            continue
        if sink.deliver_many is not None and batch is not None and batch.db is db:
            batch.pending.setdefault(sink.name, []).append(transition)
        else:
            await sink.deliver(transition, db)


# Pinned like _origin: read by every publish on every thread.
_batch: ContextVar[_Batch | None] = immortal(
    ContextVar("pager_transition_batch", default=None)
)


@asynccontextmanager
async def batched(db: Database) -> AsyncIterator[None]:
    """Transitions published inside, on ``db``, reach each sink that has a
    ``deliver_many`` in ONE call when the scope ends without raising (in the
    same transaction, in publish order); other sinks still see each one as
    it is published. Nested scopes join the outer one."""
    if _batch.get() is not None:
        yield
        return
    batch = _Batch(db)
    token = _batch.set(batch)
    try:
        yield
    finally:
        _batch.reset(token)
    registered = _SINKS.snapshot()
    for name, transitions in batch.pending.items():
        sink = registered.get(name)
        if sink is not None and sink.deliver_many is not None:
            await sink.deliver_many(tuple(transitions), db)


def status_data(**values: JSONValue) -> JSONObject:
    """A transition's ``data``, dropping what is unknown (None)."""
    return {k: v for k, v in values.items() if v is not None}


for _cls in (Transition, Sink, _Batch):
    pin_class(_cls)
del _cls

__all__ = [
    "SCHEMA_VERSION",
    "Sink",
    "Subject",
    "Transition",
    "batched",
    "caused_by",
    "publish",
    "register_sink",
    "sinks",
    "status_data",
    "unregister_sink",
]
