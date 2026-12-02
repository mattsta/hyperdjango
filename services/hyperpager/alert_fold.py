"""An alert's lifetimes, as a pure fold over its events (plan row B2, I4, I14).

The events of one ``(service, dedup_key)`` are folded in EFFECTIVE order:

* an event's effective instant is the source's own timestamp when the source
  states one within :data:`SOURCE_SKEW_MAX` of when it was received, else the
  receive instant — a source a few seconds out of order is put back in order,
  a source whose clock is wrong cannot rewrite history;
* ties are broken by what the event is (trigger before acknowledge before
  resolve) and then by its content, never by when it arrived.

So the fold depends on the SET of events and not on the order they reached
the platform — the order-tolerance claim (I14) holds by construction: a
resolve that overtook its trigger on the wire still closes it, a retry is one
more trigger inside the same lifetime, and every permutation of one stream
folds to one answer.

The fold: a trigger opens a lifetime when none is open (and otherwise joins
it, its summary becoming the alert's); an acknowledge marks an open lifetime
acknowledged; a resolve closes it. An acknowledge or a resolve with no open
lifetime changes nothing. Lifetimes never overlap (I4: one open alert per key).

A lifetime's identity is its earliest-RECEIVED trigger (the smallest event
id): later events, however they reorder the fold, only move a lifetime's
bounds or split it at a resolve that arrived late — a lifetime that existed
keeps its identity, so whatever was built on an alert (an incident, row B3)
still names it.

An event may stand for several: ``FoldEvent.repeats`` counts the identical
repeats AT ITS INSTANT that the writer counted on it instead of storing
(they tie with it on everything the order reads, so no event can ever be
ordered between them and it — whichever lifetime holds it holds them, and
they move nothing but that lifetime's count). A lifetime's ``events`` counts
them; its ``coalesced`` says how many of its events are counted, not stored.

The fold is a left fold over events in effective order, so it can be resumed
at any instant ``t``: folding the events at or after ``t`` from the
:class:`Prefix` the earlier ones leave (the lifetime open just before ``t``,
reduced to what the fold reads of it — start, identity, how many events,
first acknowledgement, latest trigger's content, last instant) gives the same
lifetimes as folding everything (``prefix_of``; the property test holds it).
The writer resumes there, so an out-of-order event costs the events at and
after its own instant, never the whole history of the lifetime it lands in.

An open lifetime's SETTLED events — those before a horizon no later event can
order before — can be compacted (:func:`compaction_keeps`): what a fold reads
of them, from any instant at or after the horizon or before the lifetime
began, is its identity, its first trigger, its latest trigger, its first and
latest acknowledgement, and how many there were (each with its repeats). Keeping those rows and
counting the rest gives the same lifetimes as keeping them all, so long as no
later event lands between the lifetime's start and the horizon (the intake
orders one that would at the horizon instead) — the property test holds it.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from hyperdjango.immortal import pin_class
from services.hyperpager.models.events import EventAction, Severity

SOURCE_SKEW_MAX = timedelta(minutes=5)
"""How far a source's own timestamp may be from the receive instant and
still order its event."""

UNSETTLED_SPAN = 2 * SOURCE_SKEW_MAX
"""The longest an event stays unsettled after it is received: its effective
instant is at most ``SOURCE_SKEW_MAX`` after receipt, and it settles once
every later event must order after it — ``SOURCE_SKEW_MAX`` past that."""

_RANK: frozendict[EventAction, int] = frozendict(
    {EventAction.TRIGGER: 0, EventAction.ACKNOWLEDGE: 1, EventAction.RESOLVE: 2}
)


def effective_instant(source_time: datetime | None, received_at: datetime) -> datetime:
    """The instant an event is folded at (module docstring)."""
    if source_time is None:
        return received_at
    if abs(source_time - received_at) <= SOURCE_SKEW_MAX:
        return source_time
    return received_at


@dataclass(frozen=True, slots=True)
class FoldEvent:
    """One event as the fold reads it."""

    id: int
    action: EventAction
    at: datetime
    summary: str = ""
    source: str = ""
    severity: Severity | None = None
    detail: str = ""
    """Everything else the event states, as one canonical text — the last tie
    breaker, so two events that differ in anything order the same way on
    every replica and in every arrival order."""
    repeats: int = 0
    """Identical repeats at this event's instant counted on it, not stored
    (module docstring): each is one more event of the lifetime holding it.
    Not part of the order — an event and its repeats tie."""


def order_key(event: FoldEvent) -> tuple[datetime, int, str, str, str, str]:
    return (
        event.at,
        _RANK[event.action],
        event.summary,
        event.source,
        "" if event.severity is None else event.severity.value,
        event.detail,
    )


@dataclass(frozen=True, slots=True)
class Lifetime:
    """One lifetime of an alert: ``[start, end)`` (``end`` None: open)."""

    opened_by: int
    start: datetime
    end: datetime | None
    acknowledged_at: datetime | None
    summary: str
    source: str
    severity: Severity | None
    event_ids: tuple[int, ...]
    last_event_at: datetime
    prior_events: int = 0
    """Events of the lifetime folded before the resume instant (the
    :class:`Prefix`'s), not in ``event_ids``."""
    prior_coalesced: int = 0
    """How many of ``prior_events`` are counted, not stored."""
    repeats: int = 0
    """The repeats counted on the events of ``event_ids``."""

    @property
    def is_open(self) -> bool:
        return self.end is None

    @property
    def events(self) -> int:
        """How many events the lifetime holds, before and after a resume,
        counted repeats included."""
        return self.prior_events + len(self.event_ids) + self.repeats

    @property
    def coalesced(self) -> int:
        """How many of ``events`` are counted, not stored."""
        return self.prior_coalesced + self.repeats


@dataclass(frozen=True, slots=True)
class Prefix:
    """The lifetime open just before a resume instant, as the fold reads it:
    ``opened_by`` the smallest id among its triggers so far, ``events`` how
    many events it holds (``coalesced`` of them counted, not stored),
    ``summary``/``source``/``severity`` its latest trigger's (in effective
    order), ``last_at`` its last event's instant."""

    start: datetime
    opened_by: int
    events: int
    acknowledged_at: datetime | None
    summary: str
    source: str
    severity: Severity | None
    last_at: datetime
    coalesced: int = 0


@dataclass(slots=True)
class _Open:
    start: datetime
    trigger_ids: list[int]
    event_ids: list[int]
    acknowledged_at: datetime | None
    summary: str
    source: str
    severity: Severity | None
    last_at: datetime
    prior_events: int = 0
    prior_coalesced: int = 0
    repeats: int = 0


def _closed(state: _Open, end: datetime | None) -> Lifetime:
    return Lifetime(
        opened_by=min(state.trigger_ids),
        start=state.start,
        end=end,
        acknowledged_at=state.acknowledged_at,
        summary=state.summary,
        source=state.source,
        severity=state.severity,
        # A set: content-identical events (a retry) tie in the order and
        # fold alike, so their arrival order must not show here.
        event_ids=tuple(sorted(state.event_ids)),
        last_event_at=state.last_at,
        prior_events=state.prior_events,
        prior_coalesced=state.prior_coalesced,
        repeats=state.repeats,
    )


@dataclass(slots=True)
class _Group:
    """Content-identical events at one instant: one representative, every
    id, and the repeats counted on them."""

    event: FoldEvent
    ids: list[int]
    repeats: int


def _groups(events: Iterable[FoldEvent]) -> list[_Group]:
    """``events`` in effective order, content-identical ones together: one
    representative and every id that shares its order key. Events that tie
    on everything the order reads (a retry, the same resolve sent twice) have
    one effect, so they are one step of the fold — which of them arrived
    first must not decide anything."""
    grouped: list[_Group] = []
    previous: tuple[datetime, int, str, str, str, str] | None = None
    for event in sorted(events, key=order_key):
        key = order_key(event)
        if grouped and key == previous:
            grouped[-1].ids.append(event.id)
            grouped[-1].repeats += event.repeats
        else:
            grouped.append(_Group(event, [event.id], event.repeats))
            previous = key
    return grouped


def fold(events: Iterable[FoldEvent], prefix: Prefix | None = None) -> list[Lifetime]:
    """Every lifetime ``events`` make, in order (module docstring) — resumed
    from ``prefix`` (the lifetime open before every one of ``events``) when
    given."""
    lifetimes: list[Lifetime] = []
    state: _Open | None = (
        None
        if prefix is None
        else _Open(
            start=prefix.start,
            trigger_ids=[prefix.opened_by],
            event_ids=[],
            acknowledged_at=prefix.acknowledged_at,
            summary=prefix.summary,
            source=prefix.source,
            severity=prefix.severity,
            last_at=prefix.last_at,
            prior_events=prefix.events,
            prior_coalesced=prefix.coalesced,
        )
    )
    for group in _groups(events):
        event, ids = group.event, group.ids
        if event.action is EventAction.TRIGGER:
            if state is None:
                state = _Open(
                    start=event.at,
                    trigger_ids=list(ids),
                    event_ids=list(ids),
                    acknowledged_at=None,
                    summary=event.summary,
                    source=event.source,
                    severity=event.severity,
                    last_at=event.at,
                    repeats=group.repeats,
                )
            else:
                state.trigger_ids.extend(ids)
                state.event_ids.extend(ids)
                state.repeats += group.repeats
                state.summary = event.summary
                state.source = event.source
                state.severity = event.severity
                state.last_at = event.at
        elif state is None:
            continue
        elif event.action is EventAction.ACKNOWLEDGE:
            state.event_ids.extend(ids)
            state.repeats += group.repeats
            state.last_at = event.at
            if state.acknowledged_at is None:
                state.acknowledged_at = event.at
        else:
            state.event_ids.extend(ids)
            state.repeats += group.repeats
            state.last_at = event.at
            lifetimes.append(_closed(state, event.at))
            state = None
    if state is not None:
        lifetimes.append(_closed(state, None))
    return lifetimes


def _first(event: FoldEvent) -> tuple[datetime, int]:
    return (event.at, event.id)


def compaction_keeps(settled: Iterable[FoldEvent], opened_by: int) -> frozenset[int]:
    """Which of an open lifetime's SETTLED events a compaction keeps (module
    docstring): its identity ``opened_by`` (settled itself — a lifetime whose
    identity is not yet settled is not compacted), its first trigger and first
    acknowledgement (by instant, then id), its latest trigger in effective
    order and its latest acknowledgement. Every other settled event may go.

    ``settled`` may be all of them, or any part that holds those — the first
    trigger and acknowledgement, every trigger at the latest settled instant
    and the latest acknowledgement: what the writer reads with index probes.
    """
    triggers: list[FoldEvent] = []
    acks: list[FoldEvent] = []
    for event in settled:
        if event.action is EventAction.TRIGGER:
            triggers.append(event)
        elif event.action is EventAction.ACKNOWLEDGE:
            acks.append(event)
    keep = {opened_by}
    if triggers:
        keep.add(min(triggers, key=_first).id)
        keep.add(max(triggers, key=order_key).id)
    if acks:
        keep.add(min(acks, key=_first).id)
        keep.add(max(acks, key=_first).id)
    return frozenset(keep)


def prefix_of(events: Iterable[FoldEvent]) -> Prefix | None:
    """What :func:`fold` leaves open after ``events`` (None: nothing open) —
    the state a fold of the events after all of them resumes from."""
    lifetimes = fold(events)
    if not lifetimes or not lifetimes[-1].is_open:
        return None
    last = lifetimes[-1]
    return Prefix(
        start=last.start,
        opened_by=last.opened_by,
        events=last.events,
        acknowledged_at=last.acknowledged_at,
        summary=last.summary,
        source=last.source,
        severity=last.severity,
        last_at=last.last_event_at,
        coalesced=last.coalesced,
    )


for _cls in (FoldEvent, Lifetime, Prefix):
    pin_class(_cls)
del _cls

__all__ = [
    "SOURCE_SKEW_MAX",
    "UNSETTLED_SPAN",
    "FoldEvent",
    "Lifetime",
    "Prefix",
    "compaction_keeps",
    "effective_instant",
    "fold",
    "order_key",
    "prefix_of",
]
