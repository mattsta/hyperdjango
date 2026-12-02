"""The event intake — the one module that writes ``hp_events`` and
``hp_alerts`` (plan rows B1, B2).

:func:`record_event` turns one accepted ingest request into one event row
and folds it into the alert lifetimes of its ``(service, dedup_key)``, in one
transaction, before the ``202`` is sent (claim I13: an event the caller was
told was accepted is durably recorded, and so is what it did to its alert).

The fold is :mod:`services.hyperpager.alert_fold`'s; this module keeps the
stored lifetimes (``Alert``, an interval ledger keyed by the pair) equal to
it, under the key's lock — the same lock the ledger's own verbs take, so two
replicas writing one key are serialised and the exclusion constraint (I4)
holds at every statement:

* an event after everything the key has seen (the usual case) is one step of
  the fold applied to the open alert, or a new alert for a trigger;
* anything else — a resolve that overtook its trigger, an event inside a
  closed lifetime, an event at a lifetime's boundary — refolds the key from
  the event's own instant onward, resumed from the lifetime open just before
  it (``alert_fold.Prefix``, read from that alert's row and a few index
  probes of its events, never its whole history), and reconciles the stored
  rows: each lifetime is the row named by its earliest-received trigger
  (moved, split off, re-bounded), and every event of the region is pointed
  at its lifetime. Rows are only ever added or re-bounded, never lost. An
  out-of-order event is at most ``SOURCE_SKEW_MAX`` from when it was
  received, so what a refold reads and rewrites is the events received
  around it — not every event of a lifetime open for hours.

A trigger stating exactly what a stored trigger of its key states AT THE
SAME effective instant is counted on that row (``PagerEvent.repeats``) and on
its alert instead of stored (row B14) — only those: the two tie on
everything the fold orders by, so no later event, however late, can be
ordered between them, and the count travels with the row wherever a refold
puts it. Only when storing it would move no incident either: it is
suppressed, or the row's alert is open with an unresolved incident. Every
other repeat is stored; a storm's history is bounded by compaction.

An open alert's stored history is bounded (``ALERT_HISTORY_MAX``, the
service's ``alert_history_max``): past it, the intake that stored the event
compacts the alert under the same lock — its SETTLED events (before every
instant a later event can order at) are deleted but for the few a refold
reads (``alert_fold.compaction_keeps``, and the event its incident was
decided from), at most ``COMPACT_BATCH`` at a time, and counted in
``coalesced_count``. An event that would order inside the history a
compaction deleted (only an instant past the skew bound can) is ordered at
the compaction's horizon, so every refold stays the fold of every event
(I14).

What it refuses, by name (``EventRefused``, 400 with the field in
``errors``): a trigger with no payload, an acknowledge or a resolve with no
``dedup_key`` (there is nothing for it to name), and an integration key that
no longer names a service of the organization. A trigger without a
``dedup_key`` is given one (Events v2): the response carries it, so the
caller can acknowledge and resolve what it opened.

``INGEST`` is where an integration key travels: the ``routing_key`` of an
Events v2 body, the password of HTTP Basic or a bearer token (Alertmanager's
``basic_auth`` / ``authorization``), or ``X-Routing-Key`` — on ``/v2`` only.
"""

import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from hyperdjango.audit import SYSTEM_ACTOR, Actor
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import F, Q
from hyperdjango.immortal import pin_class
from hyperdjango.immortal_compat import immortal
from hyperdjango.locks import locked_key
from hyperdjango.logging import logger
from hyperdjango.native import fast_json_dumps, token_hex
from hyperdjango.orgs import require_org_id
from hyperdjango.orgs.resource_keys import KeyTransport
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.types import JSONValue
from hyperdjango.write_authority import authority_objects
from services.hyperpager import bus, observability
from services.hyperpager.alert_fold import (
    SOURCE_SKEW_MAX,
    UNSETTLED_SPAN,
    FoldEvent,
    Lifetime,
    Prefix,
    compaction_keeps,
    effective_instant,
    fold,
    order_key,
)
from services.hyperpager.bus import Subject, Transition, status_data
from services.hyperpager.config import load_hyperpager_config
from services.hyperpager.decide import decide_event, service_view
from services.hyperpager.incidents import AlertChange, on_alerts
from services.hyperpager.models.events import (
    ORIGIN_ID_MAX,
    ORIGIN_IDS_MAX,
    Alert,
    AlertState,
    EventAction,
    IntegrationKey,
    PagerEvent,
    Severity,
)
from services.hyperpager.models.incidents import Incident, IncidentState
from services.hyperpager.models.maintenance import MaintenanceWindow

_THIS = sys.modules[__name__]

_events_total = _tel_metrics.CounterVec(
    "hyperdjango_pager_events_total",
    "Events received, by action and what became of them: stored as a row, or "
    "coalesced (an identical same-instant repeat counted on its stored twin).",
    label_names=("action", "outcome"),
)

_looped_total = _tel_metrics.Counter(
    "hyperdjango_pager_events_looped_total",
    "Events whose origin chain reached the hop bound: recorded, nothing published.",
)
_compacted_total = _tel_metrics.Counter(
    "hyperdjango_pager_events_compacted_total",
    "Settled events of open alerts deleted by compaction past ALERT_HISTORY_MAX "
    "(counted on their alert's coalesced_count).",
)
_suppressed_total = _tel_metrics.Counter(
    "hyperdjango_pager_events_suppressed_total",
    "Events a routing rule suppressed: recorded and folded, no incident moved.",
)

INGEST = KeyTransport(
    prefixes=("/v2",),
    header="x-routing-key",
    bearer=True,
    basic=True,
    json_field="routing_key",
)
"""Where an integration key travels, and the only paths it is read on."""

INGEST_SCOPE = "pager.events.write"
"""The scope an integration key is minted with, and ingest requires."""


class EventRefused(ValueError):
    """An event that cannot be recorded as stated (400; ``errors`` names
    the field)."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.errors = {field: [message]}


def _errors(exc: BaseException) -> dict[str, list[str]]:
    return exc.errors if isinstance(exc, EventRefused) else {}


register_exception_status(EventRefused, 400, safe_detail=True, errors=_errors)

ORIGIN_HEADER = "Hyper-Origin"
"""The request header an automation states an event's origin chain in: the
ids of the moves that led to it, oldest first, comma-separated — what it
received in a webhook or a change record (``origin``) followed by that
transition's ``id`` (row C18)."""

_ORIGIN_ID = immortal(re.compile(rf"[A-Za-z0-9._:-]{{1,{ORIGIN_ID_MAX}}}\Z"))

_CONFIG = load_hyperpager_config()

HOPS_MAX = _CONFIG.origin_hops_max
if not 1 <= HOPS_MAX <= ORIGIN_IDS_MAX:
    raise ValueError(
        f"origin_hops_max is 1 to {ORIGIN_IDS_MAX}, not {HOPS_MAX} "
        "(HYPERPAGER_ORIGIN_HOPS_MAX)"
    )

COMPACT_BATCH = 1000
"""The most settled events one compaction deletes: an intake that compacts
pays a bounded delete, and the next compaction is at least this many events
of the alert later (the default ``ALERT_HISTORY_MAX`` leaves room for it)."""

COMPACTION_KEPT_MAX = 6
"""The most settled events a compaction keeps: the identity, the first and
the latest trigger, the first and the latest acknowledgement, and the event
the alert's incident was decided from."""

UNSETTLED_AT_CEILING = int(
    _CONFIG.ingest_ceiling_per_minute * (UNSETTLED_SPAN / timedelta(minutes=1))
)
"""The most events one key can hold that no compaction may touch: every
event received within ``UNSETTLED_SPAN``, at the service's ingest ceiling."""

ALERT_HISTORY_FLOOR = 64
"""The smallest ``alert_history_max`` a deployment may choose: well above
what a compaction keeps, so a compaction always has something to delete."""
ALERT_HISTORY_CEILING = 1 << 20
"""The largest: about 1 GB of rows on one alert."""

ALERT_HISTORY_MAX = _CONFIG.alert_history_max
"""The most events one open alert stores (``alert_history_max``): past it,
its settled events are compacted, so the stored history stays within it
while it exceeds what one key can hold unsettled (``UNSETTLED_AT_CEILING``
plus ``COMPACTION_KEPT_MAX``) and ingest stays within the ceiling —
cluster-wide with the database rate-limit backend, per replica with the
in-memory one. The doctor's ``pager/alert_history`` says when either does
not hold."""
if not ALERT_HISTORY_FLOOR <= ALERT_HISTORY_MAX <= ALERT_HISTORY_CEILING:
    raise ValueError(
        f"alert_history_max (HYPERPAGER_ALERT_HISTORY_MAX) is {ALERT_HISTORY_MAX}: "
        f"it is {ALERT_HISTORY_FLOOR} to {ALERT_HISTORY_CEILING}"
    )


def checked_origin(origin: Sequence[str]) -> tuple[str, ...]:
    """``origin`` as an event's chain, or :class:`EventRefused` naming why
    not: at most ``ORIGIN_IDS_MAX`` ids of ``[A-Za-z0-9._:-]``."""
    if len(origin) > ORIGIN_IDS_MAX:
        raise EventRefused(
            "origin", f"an origin chain names at most {ORIGIN_IDS_MAX} ids"
        )
    for one in origin:
        if _ORIGIN_ID.match(one) is None:
            raise EventRefused(
                "origin",
                f"an origin id is 1 to {ORIGIN_ID_MAX} of A-Z a-z 0-9 . _ : -",
            )
    return tuple(origin)


def parse_origin(header: str) -> tuple[str, ...]:
    """The chain a ``Hyper-Origin`` header states (empty: none)."""
    if not header.strip():
        return ()
    if len(header) > ORIGIN_IDS_MAX * (ORIGIN_ID_MAX + 2):
        raise EventRefused(
            "origin", f"an origin chain names at most {ORIGIN_IDS_MAX} ids"
        )
    return checked_origin([part.strip() for part in header.split(",")])


@dataclass(frozen=True, slots=True)
class EventPayload:
    """What a trigger states about the problem (Events v2 ``payload``)."""

    summary: str
    source: str
    severity: Severity
    timestamp: datetime | None = None
    component: str = ""
    group: str = ""
    event_class: str = ""
    custom_details: dict[str, JSONValue] | None = None


# What a display field (summary, source …) cannot hold of a source's text:
# the C0 controls but TAB, LF and CR, and a lone surrogate (no encoding).
_UNSHOWN = immortal(re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]|[\ud800-\udfff]"))


def shown_text(text: str, limit: int) -> str:
    """A source's ``text`` as a display field holds it: controls but TAB, LF
    and CR made spaces, a lone surrogate U+FFFD (an adapter keeps the exact
    text in the event's details), at most ``limit`` characters."""
    clean = _UNSHOWN.sub(lambda m: "\ufffd" if m.group() >= "\ud800" else " ", text)
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


@dataclass(frozen=True, slots=True)
class StatedEvent:
    """One event as an adapter states it from a source's own payload
    (Alertmanager, a declared mapping): what :func:`record_event` records."""

    action: EventAction
    dedup_key: str | None
    payload: EventPayload | None
    timestamp: datetime | None


async def record_event(
    integration_key_id: int | None,
    action: EventAction,
    *,
    dedup_key: str | None,
    payload: EventPayload | None,
    timestamp: datetime | None = None,
    actor: Actor = SYSTEM_ACTOR,
    origin: Sequence[str] = (),
    at: datetime | None = None,
    service_id: int | None = None,
    db: Database,
) -> PagerEvent:
    """Record one event for the service the key names (or, with no key, for
    ``service_id`` — an event HyperPager makes itself, a heartbeat's miss),
    now; the row — :func:`_record` below, measured: its span
    (``pager.ingest``) and, when it pages, its I10 instant (row C15)."""
    with observability.intake(db):
        async with observability.TRACER.start_span_async("pager.ingest") as span:
            row = await _record(
                integration_key_id,
                action,
                dedup_key=dedup_key,
                payload=payload,
                timestamp=timestamp,
                actor=actor,
                origin=origin,
                at=at,
                service_id=service_id,
                db=db,
            )
            if span.handle != 0:
                span.set_attr_str("pager.action", action.value)
                span.set_attr_int("pager.service_id", row.service_id)
                span.set_attr_bool("pager.suppressed", row.suppressed)
            return row


async def _window_holds(window_id: int, at: datetime, db: Database) -> bool:
    """Whether maintenance window ``window_id`` still holds an event received
    at ``at``, read under a SHARED lock of the window held to this intake's
    commit: its end (``maintenance_windows``) takes the lock exclusively, so
    it waits for every intake the window is holding, and an intake after it
    reads the window released — no held event is ever left behind (C24)."""
    await locked_key(db, MaintenanceWindow._meta.table, window_id, shared=True)
    window = await MaintenanceWindow.objects.using(db).filter(id=window_id).first()
    return (
        window is not None
        and window.released_at is None
        and window.starts_at <= at < window.ends_at
    )


async def _record(
    integration_key_id: int | None,
    action: EventAction,
    *,
    dedup_key: str | None,
    payload: EventPayload | None,
    timestamp: datetime | None = None,
    actor: Actor = SYSTEM_ACTOR,
    origin: Sequence[str] = (),
    at: datetime | None = None,
    service_id: int | None = None,
    db: Database,
) -> PagerEvent:
    """Record one event for the service the key names (or, with no key, for
    ``service_id`` — an event HyperPager makes itself, a heartbeat's miss),
    now; the row
    (``dedup_key`` set — given one for a trigger that stated none).

    ``timestamp`` is when the source says the event happened — for any
    action (an acknowledge or a resolve has no payload to say it in); a
    trigger that states none falls back to ``payload.timestamp``. It orders
    the event when it is within ``SOURCE_SKEW_MAX`` of receipt
    (``alert_fold.effective_instant``); an event stating no time is ordered
    when it was received. ``at`` is when it was received — now, unless the
    caller owns the moment (D21: an in-process test of what time does; the
    HTTP surface never passes it). ``origin`` is the chain of moves that led
    to it (``Hyper-Origin``): every transition it makes carries it, and at
    ``HOPS_MAX`` the event is the end of a loop — recorded, folded,
    suppressed, and nothing it did is published (row C18)."""
    require_org_id()
    chain = checked_origin(origin)
    if integration_key_id is not None:
        key = (
            await IntegrationKey.objects.using(db).filter(id=integration_key_id).first()
        )
        if key is None:
            raise EventRefused("routing_key", "the integration key names no service")
        own_service, key_id = key.service_id, key.id
    else:
        if service_id is None:
            raise EventRefused("routing_key", "an event names its key or its service")
        own_service, key_id = service_id, None
    if action is EventAction.TRIGGER and payload is None:
        raise EventRefused("payload", "a trigger states its payload")
    if action is not EventAction.TRIGGER and not dedup_key:
        raise EventRefused(
            "dedup_key", f"an {action.value} names the alert's dedup_key"
        )
    stated = payload
    # Provisional until the rules have decided (re-stamped below).
    received_at = at if at is not None else utc_now()
    source_time = (
        timestamp
        if timestamp is not None
        else (None if stated is None else stated.timestamp)
    )
    effective = effective_instant(source_time, received_at)
    row = PagerEvent(
        service_id=own_service,
        integration_key_id=key_id,
        action=action,
        dedup_key=dedup_key or token_hex(16),
        received_at=received_at,
        source_time=source_time,
        effective_at=effective,
        # Settled as an event of no alert until the fold puts it in one.
        settles_at=effective + SOURCE_SKEW_MAX,
        summary="" if stated is None else stated.summary,
        source="" if stated is None else stated.source,
        severity=None if stated is None else stated.severity,
        stated_severity=None if stated is None else stated.severity,
        component="" if stated is None else stated.component,
        group="" if stated is None else stated.group,
        event_class="" if stated is None else stated.event_class,
        custom_details={}
        if stated is None or stated.custom_details is None
        else stated.custom_details,
        origin=list(chain),
    )
    # The event-stage routing rules, before the lock: a route decides which
    # service's key is locked.
    view = await service_view(own_service, db)
    if view is None:
        raise EventRefused("service", f"no service {own_service} in the organization")
    decided = await decide_event(row, view, at=received_at, db=db)
    # A maintenance window of the service the event is now on (row C11):
    # recorded and folded, no incident — unless its severity passes the
    # window. Read before the restamp below (nothing is awaited after it).
    window_id: int | None = None
    if not decided.suppressed:
        target = (
            view
            if decided.service_id == own_service
            else await service_view(decided.service_id, db)
        )
        span = None if target is None else target.window_at(received_at)
        if span is not None and (
            decided.severity is None
            or decided.severity.value not in span.pass_severities
        ):
            window_id = span.id
    # Stamped again now, with nothing awaited between this and the key's
    # lock: two events of one key are received in the order their
    # transactions take the lock, so a later one does not commit ahead of an
    # earlier one and send it down the refold (the decision's own awaits
    # would otherwise sit inside that window).
    received_at = at if at is not None else utc_now()
    effective = effective_instant(source_time, received_at)
    row.received_at, row.effective_at = received_at, effective
    row.settles_at = effective + SOURCE_SKEW_MAX
    if decided.service_id != own_service:
        row.service_id, row.routed_from_service_id = decided.service_id, own_service
    row.severity = decided.severity
    row.urgency, row.priority = decided.urgency, decided.priority
    row.labels, row.suppressed = dict(decided.labels), decided.suppressed
    row.grouping = decided.grouping
    row.grouping_window_seconds = decided.grouping_window_seconds
    if window_id is not None:
        row.suppressed, row.maintenance_window_id = True, window_id
    # The hop bound is the deployment's and no rule lifts it (rules see the
    # count as event.hops and may stop sooner).
    row.looped = len(chain) >= HOPS_MAX
    if row.looped:
        row.suppressed = True
    row.decision = decided.trace
    # One transaction under the key's lock, committed before the caller
    # answers: the event and what it did to its alert are durable by the time
    # the 202 is written (I13).
    # Every transition this event makes carries its origin chain (C18).
    with bus.caused_by(chain):
        async with db.transaction(), bus.batched(db):
            locked_at = await locked_key(
                db, Alert._meta.table, row.service_id, row.dedup_key
            )
            if at is not None:
                # A stated instant (a test, a deadline's release) stamps what
                # this intake writes and groups at — never before the lock's
                # clock, so writers still agree on order (plan D21, row C12).
                locked_at = max(locked_at, at)
            if row.maintenance_window_id is not None and not await _window_holds(
                row.maintenance_window_id, received_at, db
            ):
                # The view the window was read from was older than its end or
                # its release (row C24): not held — the event pages as ever.
                row.maintenance_window_id = None
                row.suppressed = decided.suppressed or row.looped
            anchor = await _anchor(row.service_id, row.dedup_key, row.effective_at, db)
            floor = _compaction_floor(anchor, row.effective_at)
            if floor is not None:
                # Inside a compacted lifetime's gone history (possible only
                # for an instant past the skew bound — a deadline fired late,
                # a replica's clock): ordered at the horizon.
                row.effective_at, row.settles_at = floor, floor + SOURCE_SKEW_MAX
                anchor = await _anchor(row.service_id, row.dedup_key, floor, db)
            coalesced = action is EventAction.TRIGGER and await _coalesced(row, db)
            compacted = 0
            if coalesced:
                # Counted on its stored twin at the same instant, not stored
                # (row B14): it moves nothing but that lifetime's count.
                changes: list[AlertChange] = []
            else:
                await row.save(db=db)
                # Settled: before every instant a later event can order at,
                # by this intake's clock — the earlier of when it was received
                # and the lock's (D21: a stated instant is both).
                horizon = min(received_at, locked_at) - SOURCE_SKEW_MAX
                changes, compacted = await _fold_in(row, anchor, horizon, db)
                # Each alert this event moved, on the bus (row C1), before what
                # its incident does: the event's id is the alert move's sequence.
                # The end of a loop publishes nothing: an automation answering an
                # alert's webhook would otherwise loop on alerts alone.
                for change in [] if row.looped else changes:
                    if change.before is not change.after:
                        await bus.publish(
                            Transition(
                                Subject.ALERT,
                                change.alert_id,
                                row.id,
                                change.after.value,
                                locked_at,
                                actor,
                                row.tenant_id,
                                row.service_id,
                                status_data(
                                    previous=None
                                    if change.before is None
                                    else change.before.value,
                                    dedup_key=row.dedup_key,
                                    suppressed=row.suppressed or None,
                                ),
                            ),
                            db,
                        )
            # What the alerts did moves their incidents, in this transaction —
            # unless a rule suppressed the event: the alert keeps the source's
            # truth, and no incident moves for it.
            if changes and not row.suppressed:
                await on_alerts(
                    changes,
                    event=row,
                    action=row.action,
                    actor=actor,
                    at=locked_at,
                    now=received_at,
                    db=db,
                )
    # Counted once committed: a rolled-back intake recorded nothing.
    _events_total.inc_tuple((action.value, "coalesced" if coalesced else "stored"))
    if compacted:
        _compacted_total.inc(compacted)
    if row.suppressed:
        _suppressed_total.inc()
    if row.looped:
        _looped_total.inc()
        logger.warning(
            "event {e} on service {s} ended an automation loop: its origin "
            "chain is {n} moves long (HYPERPAGER_ORIGIN_HOPS_MAX {m}); recorded, "
            "nothing published",
            e=row.id,
            s=row.service_id,
            n=len(chain),
            m=HOPS_MAX,
        )
    return row


# ── The fold, kept ───────────────────────────────────────────────────────────


def _fold_event(event: PagerEvent) -> FoldEvent:
    detail = fast_json_dumps(
        {
            "component": event.component,
            "group": event.group,
            "class": event.event_class,
            "details": dict(sorted(event.custom_details.items())),
        }
    )
    return FoldEvent(
        id=event.id,
        action=event.action,
        at=event.effective_at,
        summary=event.summary,
        source=event.source,
        severity=event.severity,
        detail=detail.decode("utf-8") if isinstance(detail, bytes) else detail,
        repeats=event.repeats,
    )


def _state_of(life: Lifetime) -> AlertState:
    if life.end is not None:
        return AlertState.RESOLVED
    if life.acknowledged_at is not None:
        return AlertState.ACKNOWLEDGED
    return AlertState.TRIGGERED


async def _anchor(
    service_id: int, dedup_key: str, at: datetime, db: Database
) -> Alert | None:
    """The lifetime whose CLOSED span holds ``at``: a trigger at exactly a
    lifetime's resolve instant folds before that resolve, so it is that
    lifetime's."""
    return (
        await Alert.objects.using(db)
        .filter(service_id=service_id, dedup_key=dedup_key, valid_from__lte=at)
        .filter(Q(valid_until=None) | Q(valid_until__gte=at))
        .order_by("-valid_from")
        .first()
    )


def _compaction_floor(anchor: Alert | None, at: datetime) -> datetime | None:
    """The instant an event at ``at`` is ordered at instead, when ``at`` lies
    inside the history a compaction of ``anchor`` deleted
    (``[valid_from, compacted_before)``); None: where it is."""
    if (
        anchor is None
        or anchor.compacted_before is None
        or not anchor.valid_from <= at < anchor.compacted_before
    ):
        return None
    return anchor.compacted_before


async def _fold_in(
    event: PagerEvent, anchor: Alert | None, horizon: datetime, db: Database
) -> tuple[list[AlertChange], int]:
    """Keep the key's stored lifetimes equal to the fold with ``event`` in
    it (``anchor``: the lifetime whose closed span holds its instant); what
    that did to each alert it made or moved, and how many settled events a
    compaction past ``ALERT_HISTORY_MAX`` deleted (settled: before
    ``horizon``)."""
    key = {"service_id": event.service_id, "dedup_key": event.dedup_key}
    at = event.effective_at
    # The fast path is the fold's next step only when nothing of the key lies
    # at or after this instant: no other event (an acknowledge or resolve that
    # found no alert when it arrived still counts — it may belong to a
    # lifetime this event opens) and so no later lifetime.
    ahead = (
        await PagerEvent.objects.using(db)
        .filter(**key, effective_at__gte=at)
        .exclude(id=event.id)
        .exists()
    )
    if not ahead:
        if anchor is not None and anchor.valid_until is None:
            return await _step(anchor, event, horizon, db)
        if anchor is None:
            if event.action is EventAction.TRIGGER:
                made = await _insert(
                    key,
                    Lifetime(
                        opened_by=event.id,
                        start=at,
                        end=None,
                        acknowledged_at=None,
                        summary=event.summary,
                        source=event.source,
                        severity=event.severity,
                        event_ids=(event.id,),
                        last_event_at=at,
                    ),
                    db,
                )
                return [AlertChange(made.id, None, made.state, made)], 0
            # An acknowledge or a resolve no open alert is there for: kept as
            # an event, belonging to nothing.
            return [], 0
    return await _refold(key, at, anchor, horizon, db)


_CONTENT_COLUMNS = (
    "id",
    "action",
    "effective_at",
    "summary",
    "source",
    "severity",
    "component",
    "group",
    "event_class",
    "custom_details",
    "repeats",
)
"""The columns :func:`_content` reads (through ``_fold_event``)."""


def _content(event: PagerEvent) -> tuple[str, str, str, str]:
    """What a trigger states, as the fold compares it (not when, not which)."""
    folded = _fold_event(event)
    return (
        folded.summary,
        folded.source,
        "" if folded.severity is None else folded.severity.value,
        folded.detail,
    )


async def _coalesced(row: PagerEvent, db: Database) -> bool:
    """Count the trigger ``row`` on its TWIN instead of storing it: a stored
    trigger of its key at the same effective instant stating exactly what it
    does (row B14). The two tie on everything the fold orders by, so no
    event, however late, can be ordered between them — whichever lifetime
    holds the twin holds the repeat, and the repeat moves nothing the fold
    decides but that lifetime's count (its last instant is already the
    twin's or later). The count is kept on the twin (``repeats``), so it
    follows the twin when a refold moves it, and on the twin's alert
    (``event_count``, ``coalesced_count``).

    Only when storing it would move no incident either: it is suppressed
    (no incident moves for it), or the twin's alert is open and its incident
    unresolved (a trigger that changes no alert's state moves nothing
    then). An alert with no incident, or whose incident a person resolved,
    is given one by a trigger — that repeat is stored. The caller holds the
    key's lock; the incident is read as committed now, so a person's resolve
    committing later orders after this repeat."""
    content = _content(row)
    twin = next(
        (
            e
            for e in await PagerEvent.objects.using(db)
            .filter(
                service_id=row.service_id,
                dedup_key=row.dedup_key,
                effective_at=row.effective_at,
                action=EventAction.TRIGGER,
            )
            .order_by("id")
            # What the comparison reads, not the event's whole row (its
            # decision trace included).
            .only(*_CONTENT_COLUMNS, "alert_id")
            .all()
            if e.alert_id is not None and _content(e) == content
        ),
        None,
    )
    if twin is None or twin.alert_id is None:
        return False
    alert = (
        await Alert.objects.using(db)
        .filter(id=twin.alert_id)
        .only("id", "valid_until", "incident_id")
        .first()
    )
    assert alert is not None  # the twin's foreign key, under the key's lock
    if not row.suppressed:
        if alert.valid_until is not None or alert.incident_id is None:
            return False
        incident = (
            await Incident.objects.using(db)
            .filter(id=alert.incident_id)
            .only("id", "state")
            .first()
        )
        if incident is None or incident.state is IncidentState.RESOLVED:
            return False
    await (
        authority_objects(PagerEvent, _THIS)
        .using(db)
        .filter(id=twin.id)
        .update(repeats=F("repeats") + 1)
    )
    await (
        authority_objects(Alert, _THIS)
        .using(db)
        .filter(id=alert.id)
        .update(
            event_count=F("event_count") + 1,
            coalesced_count=F("coalesced_count") + 1,
        )
    )
    return True


def _settles(end: datetime | None) -> datetime | None:
    """When an event of a lifetime ending at ``end`` settles (None: open)."""
    return None if end is None else end + SOURCE_SKEW_MAX


async def _step(
    alert: Alert, event: PagerEvent, horizon: datetime, db: Database
) -> tuple[list[AlertChange], int]:
    """One step of the fold applied to the open ``alert``: ``event`` is
    after everything it holds."""
    alerts = authority_objects(Alert, _THIS).using(db).filter(id=alert.id)
    at = event.effective_at
    count = alert.event_count + 1
    after = alert.state
    if event.action is EventAction.TRIGGER:
        await alerts.update(
            summary=event.summary,
            source=event.source,
            severity=event.severity,
            event_count=count,
            last_event_at=at,
        )
    elif event.action is EventAction.ACKNOWLEDGE:
        acknowledged = (
            alert.acknowledged_at if alert.acknowledged_at is not None else at
        )
        after = AlertState.ACKNOWLEDGED
        await alerts.update(
            acknowledged_at=acknowledged,
            state=AlertState.ACKNOWLEDGED,
            event_count=count,
            last_event_at=at,
        )
    else:
        after = AlertState.RESOLVED
        await alerts.update(
            valid_until=at,
            ended_at=utc_now(),
            reason="resolved",
            state=AlertState.RESOLVED,
            event_count=count,
            last_event_at=at,
        )
    events = authority_objects(PagerEvent, _THIS).using(db)
    await events.filter(id=event.id).update(alert_id=alert.id, settles_at=None)
    if after is AlertState.RESOLVED:
        await events.filter(alert_id=alert.id).update(settles_at=_settles(at))
        return [AlertChange(alert.id, alert.state, after)], 0
    # Its stored history: every event counted less those not stored.
    stored = count - alert.coalesced_count
    compacted = (
        await _compact(alert.id, horizon, db) if stored > ALERT_HISTORY_MAX else 0
    )
    return [AlertChange(alert.id, alert.state, after)], compacted


async def _insert(key: dict[str, int | str], life: Lifetime, db: Database) -> Alert:
    alert = Alert(
        **key,
        opened_by_event_id=life.opened_by,
        valid_from=life.start,
        valid_until=life.end,
        ended_at=None if life.end is None else utc_now(),
        reason="" if life.end is None else "resolved",
        state=_state_of(life),
        acknowledged_at=life.acknowledged_at,
        summary=life.summary,
        source=life.source,
        severity=life.severity,
        event_count=life.events,
        coalesced_count=life.coalesced,
        last_event_at=life.last_event_at,
    )
    await alert.save(db=db)
    await (
        authority_objects(PagerEvent, _THIS)
        .using(db)
        .filter(id__in=list(life.event_ids))
        .update(alert_id=alert.id, settles_at=_settles(life.end))
    )
    return alert


_REGION_COLUMNS = (*_CONTENT_COLUMNS, "alert_id")
"""What a refold reads of each event of its region (never the decision trace)."""


async def _prefix(
    anchor: Alert, cut: datetime, region: list[PagerEvent], db: Database
) -> Prefix:
    """The lifetime ``anchor`` as the fold leaves it just before ``cut``
    (``anchor.valid_from < cut``, and ``cut`` inside its closed span): read
    from its row and index probes of its events, never by loading them.

    Its events before ``cut`` are the ones counted on it less those of the
    region, each with its repeats; ``coalesced`` of them are not stored (its
    ``coalesced_count`` less the region's repeats). Its identity is the
    row's unless that trigger lies at or after ``cut``, when it is the
    smallest id among its triggers before. Its acknowledgement is the row's if before ``cut``.
    Its content is the latest of its triggers before ``cut`` in effective
    order (the ones at that instant compared as the fold compares them)."""
    events = PagerEvent.objects.using(db).filter(
        alert_id=anchor.id, effective_at__lt=cut
    )
    triggers = events.filter(action=EventAction.TRIGGER)
    resumed = [e for e in region if e.alert_id == anchor.id]
    opened_by = anchor.opened_by_event_id
    if any(e.id == opened_by for e in resumed):
        first = await triggers.order_by("id").only("id").first()
        assert first is not None  # the lifetime began before ``cut``
        opened_by = first.id
    newest = await triggers.order_by("-effective_at").only("effective_at").first()
    assert newest is not None  # a lifetime begins with a trigger
    latest = max(
        (
            _fold_event(e)
            for e in await triggers.filter(effective_at=newest.effective_at)
            .only(*_CONTENT_COLUMNS)
            .all()
        ),
        key=order_key,
    )
    acknowledged = (
        await events.filter(action=EventAction.ACKNOWLEDGE)
        .order_by("-effective_at")
        .only("effective_at")
        .first()
    )
    last_at = newest.effective_at
    if acknowledged is not None and acknowledged.effective_at > last_at:
        last_at = acknowledged.effective_at
    repeats = sum(e.repeats for e in resumed)
    return Prefix(
        start=anchor.valid_from,
        opened_by=opened_by,
        events=anchor.event_count - len(resumed) - repeats,
        coalesced=anchor.coalesced_count - repeats,
        acknowledged_at=anchor.acknowledged_at
        if anchor.acknowledged_at is not None and anchor.acknowledged_at < cut
        else None,
        summary=latest.summary,
        source=latest.source,
        severity=latest.severity,
        last_at=last_at,
    )


async def _refold(
    key: dict[str, int | str],
    cut: datetime,
    anchor: Alert | None,
    horizon: datetime,
    db: Database,
) -> tuple[list[AlertChange], int]:
    """Refold the key from ``cut`` — resumed from ``anchor`` (the lifetime
    whose closed span holds ``cut``) as it stood just before, when it began
    earlier — and reconcile the stored rows."""
    region = (
        await PagerEvent.objects.using(db)
        .filter(**key, effective_at__gte=cut)
        .only(*_REGION_COLUMNS)
        .all()
    )
    resumed = anchor if anchor is not None and anchor.valid_from < cut else None
    prefix = None if resumed is None else await _prefix(resumed, cut, region, db)
    lifetimes = fold((_fold_event(e) for e in region), prefix)
    stored = [
        *([] if resumed is None else [resumed]),
        *await Alert.objects.using(db).filter(**key, valid_from__gte=cut).all(),
    ]
    by_identity = {a.opened_by_event_id: a for a in stored}
    produced = {life.opened_by for life in lifetimes}
    lost = sorted(set(by_identity) - produced)
    if lost:
        # The fold never drops a lifetime an added event cannot remove
        # (scripts/test_hyperpager_alert_fold.py, prop_identities_survive);
        # reaching here is a broken invariant, refused before anything moves.
        raise RuntimeError(
            f"refolding {key} would lose the alerts opened by events {lost}"
        )
    # What each stored row counts that no event the refold reads holds: the
    # events a compaction deleted (with their repeats). The resumed row's are
    # before the cut, in the prefix, so it has none left over.
    region_repeats: dict[int, int] = {}
    for event in region:
        if event.alert_id is not None:
            region_repeats[event.alert_id] = (
                region_repeats.get(event.alert_id, 0) + event.repeats
            )
    compacted_of = {
        a.id: 0 if a is resumed else a.coalesced_count - region_repeats.get(a.id, 0)
        for a in stored
    }
    alerts = authority_objects(Alert, _THIS).using(db)
    events = authority_objects(PagerEvent, _THIS).using(db)
    # Collapse every stored lifetime of the region to an empty span first, so
    # the exclusion constraint holds at every statement while they move.
    for alert in stored:
        await alerts.filter(id=alert.id).update(valid_until=alert.valid_from)
    await events.filter(id__in=[e.id for e in region]).update(alert_id=None)
    changes: list[AlertChange] = []
    open_row: tuple[int, int] | None = None
    for n, life in enumerate(lifetimes):
        existing = by_identity.get(life.opened_by)
        if existing is None:
            made = await _insert(key, life, db)
            changes.append(AlertChange(made.id, None, made.state, made))
            row_id = made.id
        else:
            row_id = existing.id
            state = _state_of(life)
            changes.append(AlertChange(existing.id, existing.state, state))
            await alerts.filter(id=existing.id).update(
                valid_from=life.start,
                valid_until=life.end,
                ended_at=None if life.end is None else (existing.ended_at or utc_now()),
                reason="" if life.end is None else "resolved",
                state=state,
                acknowledged_at=life.acknowledged_at,
                summary=life.summary,
                source=life.source,
                severity=life.severity,
                # The fold counts every event it read, repeats included; what
                # a compaction deleted of a lifetime begun after the cut is
                # kept from the row.
                event_count=life.events + compacted_of[existing.id],
                coalesced_count=life.coalesced + compacted_of[existing.id],
                last_event_at=life.last_event_at,
            )
            await events.filter(id__in=list(life.event_ids)).update(
                alert_id=existing.id, settles_at=_settles(life.end)
            )
        if (
            n == 0
            and resumed is not None
            and (row_id != resumed.id or life.end != resumed.valid_until)
        ):
            # The resumed lifetime's events before the cut follow it: to the
            # row now named by its identity, settling when it now ends.
            await events.filter(alert_id=resumed.id, effective_at__lt=cut).update(
                alert_id=row_id, settles_at=_settles(life.end)
            )
        if life.is_open:
            # The stored history of the lifetime left open (at most the last).
            open_row = (row_id, life.events - life.coalesced)
    # The region's events no lifetime holds settle at their own instant.
    held = {event_id for life in lifetimes for event_id in life.event_ids}
    for event in region:
        if event.id not in held:
            await events.filter(id=event.id).update(
                settles_at=_settles(event.effective_at)
            )
    compacted = (
        await _compact(open_row[0], horizon, db)
        if open_row is not None and open_row[1] > ALERT_HISTORY_MAX
        else 0
    )
    return changes, compacted


# ── Compaction ───────────────────────────────────────────────────────────────


async def _compact(alert_id: int, horizon: datetime, db: Database) -> int:
    """Compact the open alert ``alert_id``'s settled events — those before
    ``horizon``, or before its last compaction's horizon if that is later —
    keeping the ones a fold reads (``alert_fold.compaction_keeps``) and the
    event its incident was decided from (``explain``); at most
    ``COMPACT_BATCH`` of the rest are deleted and counted in
    ``coalesced_count``. Nothing while its identity is unsettled: a refold
    from before it may still split the lifetime. Under the key's lock (the
    caller's); how many went."""
    alert = await Alert.objects.using(db).filter(id=alert_id).first()
    assert alert is not None  # the caller just wrote it, under the key's lock
    floor = alert.compacted_before
    settled_before = horizon if floor is None or floor < horizon else floor
    identity = (
        await PagerEvent.objects.using(db)
        .filter(id=alert.opened_by_event_id)
        .only("id", "alert_id", "effective_at")
        .first()
    )
    if (
        identity is None
        or identity.alert_id != alert.id
        or identity.effective_at >= settled_before
    ):
        return 0
    settled = PagerEvent.objects.using(db).filter(
        alert_id=alert.id, effective_at__lt=settled_before
    )
    triggers = settled.filter(action=EventAction.TRIGGER)
    acks = settled.filter(action=EventAction.ACKNOWLEDGE)
    newest = await triggers.order_by("-effective_at").only("effective_at").first()
    assert newest is not None  # the identity is a settled trigger
    probed = [
        _fold_event(e)
        for e in (
            # Every trigger at the latest settled instant: which of them the
            # fold reads is decided by content (``order_key``) — at most the
            # events received within UNSETTLED_SPAN of that instant.
            *await triggers.filter(effective_at=newest.effective_at)
            .only(*_CONTENT_COLUMNS)
            .all(),
            await triggers.order_by("effective_at", "id")
            .only(*_CONTENT_COLUMNS)
            .first(),
        )
        if e is not None
    ]
    for ordering in (("effective_at", "id"), ("-effective_at", "-id")):
        ack = (
            await acks.order_by(*ordering).only("id", "action", "effective_at").first()
        )
        if ack is not None:
            probed.append(FoldEvent(id=ack.id, action=ack.action, at=ack.effective_at))
    keep = set(compaction_keeps(probed, alert.opened_by_event_id))
    if alert.incident_id is not None:
        incident = (
            await Incident.objects.using(db)
            .filter(id=alert.incident_id)
            .only("id", "decision")
            .first()
        )
        decided_from = None if incident is None else incident.decision.get("event_id")
        if isinstance(decided_from, int):
            keep.add(decided_from)
    doomed = [
        e.id
        for e in await settled.exclude(id__in=sorted(keep))
        .only("id")
        .limit(COMPACT_BATCH)
        .all()
    ]
    if not doomed:
        return 0
    await authority_objects(PagerEvent, _THIS).using(db).filter(id__in=doomed).delete()
    low, high = min(doomed), max(doomed)
    await (
        authority_objects(Alert, _THIS)
        .using(db)
        .filter(id=alert.id)
        .update(
            # Each deleted row is now counted, not stored; its repeats were
            # counted, not stored, already.
            coalesced_count=F("coalesced_count") + len(doomed),
            compacted_before=settled_before,
            compacted_min_id=low
            if alert.compacted_min_id is None
            else min(low, alert.compacted_min_id),
            compacted_max_id=high
            if alert.compacted_max_id is None
            else max(high, alert.compacted_max_id),
        )
    )
    return len(doomed)


for _cls in (EventPayload, StatedEvent):
    pin_class(_cls)
del _cls

__all__ = [
    "ALERT_HISTORY_MAX",
    "COMPACTION_KEPT_MAX",
    "COMPACT_BATCH",
    "HOPS_MAX",
    "INGEST",
    "INGEST_SCOPE",
    "ORIGIN_HEADER",
    "UNSETTLED_AT_CEILING",
    "EventPayload",
    "EventRefused",
    "StatedEvent",
    "shown_text",
    "checked_origin",
    "parse_origin",
    "record_event",
]
