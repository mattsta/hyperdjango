"""HTTP surface of event ingest and integration keys (plan row B1).

    POST   /v2/enqueue                                  → Record one event (202) — PagerDuty Events v2
    GET    /api/services                                → The organization's pager services
    GET    /api/alerts?service_id=&state=&dedup_key=   → The organization's alerts (cursor pages)
    GET    /api/alerts/{id}                             → One alert and its newest events
    GET    /api/alerts/{id}/events/{event_id}/explain   → Why one of its events was decided as it was (404 naming a compaction)
    POST   /api/services/{id}/keys                      → Mint an integration key for a service (201, key shown once)
    GET    /api/services/{id}/keys                      → The service's keys (prefix, state, last use — never the key)
    POST   /api/services/{id}/keys/{key_id}/rotate      → A new key; the old one works for overlap_seconds
    DELETE /api/services/{id}/keys/{key_id}             → Revoke a key, at once

Ingest authenticates with the service's integration key and nothing else —
the ``routing_key`` of the body, the password of HTTP Basic, or
``X-Routing-Key`` (``services.hyperpager.events.INGEST``). It acts in the key's
organization as a service, metered and rate-tiered by the organization's plan;
a session cookie grants nothing there, which is why ``/v2`` is exempt from the
CSRF double-submit. The event row is written before the 202. A retry that
must not record twice sends ``Idempotency-Key`` (the platform's: the second
answer is the first's, replayed).

The body is Events v2's: ``event_action`` (trigger | acknowledge | resolve),
``dedup_key`` (≤ 255; given one on a trigger that states none), and for a
trigger ``payload`` — ``summary`` (≤ 1024), ``source``, ``severity`` (critical |
error | warning | info), optional ``timestamp``, ``component``, ``group``,
``class`` and ``custom_details`` (an object). Beyond Events v2, any event may
state ``timestamp`` — when its source says it happened — which orders it
against the key's other events inside a five-minute skew bound (a resolve that
overtook its trigger on the wire still closes it); an event stating no time
is ordered when it was received. Fields Events v2 defines that
this does not keep (``images``, ``links``, ``client``) are accepted and ignored.
Every refusal is the unified 400 naming the field.

Keys are managed by an owner or admin of the organization (an organization
API key needs ``pager.integrations.write``); a service of another
organization is the 404 a missing one is.
"""

from datetime import datetime, timedelta

from hyperdjango.app import HyperApp
from hyperdjango.audit import EntityRef, actor_of
from hyperdjango.body import QueryParams
from hyperdjango.database import get_db
from hyperdjango.exceptions import register_exception_status
from hyperdjango.guard import Require, guard
from hyperdjango.logging import logger
from hyperdjango.models import row_id_ceiling
from hyperdjango.native import fast_json_loads
from hyperdjango.orgs.resource_keys import (
    MAX_ROTATION_OVERLAP,
    RESOURCE_KEY_NAME_MAX,
    request_resource_key_id,
    resource_key,
)
from hyperdjango.ratelimit import admit
from hyperdjango.ratelimit_client import RETRY_AFTER, retry_after_value
from hyperdjango.response import Response
from hyperdjango.rest import CursorPagination
from hyperdjango.security import SecurityEvent, arecord_security_event
from hyperdjango.sns import SnsMessage, SnsSignatureInvalid, SnsType
from hyperdjango.sns import confirm as sns_confirm
from hyperdjango.sns import verify as sns_verify
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.types import JSONObject, JSONValue
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from hyperdjango.validation.core.coercion import format_datetime
from services.hyperpager.alertmanager import NotificationIn, normalize
from services.hyperpager.config import load_hyperpager_config
from services.hyperpager.events import (
    INGEST_SCOPE,
    ORIGIN_HEADER,
    EventPayload,
    StatedEvent,
    parse_origin,
    record_event,
    shown_text,
)
from services.hyperpager.explain import explain_trace, explained_json
from services.hyperpager.mapping import (
    CLOUDWATCH,
    PRESETS,
    MappingRefused,
    PayloadRefused,
    compile_mapping,
    map_events,
    preset,
    preview,
)
from services.hyperpager.models.catalog import PagerService
from services.hyperpager.models.events import (
    DEDUP_KEY_MAX,
    SHORT_TEXT_MAX,
    SUMMARY_MAX,
    Alert,
    AlertState,
    EventAction,
    IntegrationKey,
    PagerEvent,
    Severity,
)

SCOPE_SERVICES_READ = "pager.services.read"
SERVICES_PAGE_MAX = 500
"""The most services one listing answers (the catalog is an organization's
own systems — hundreds, not millions)."""
SCOPE_KEYS_READ = "pager.integrations.read"
SCOPE_KEYS_WRITE = "pager.integrations.write"
WRITER_ROLES = ("owner", "admin")

ROUTING_KEY_MAX = 512
"""Longer than any key this platform mints; a longer one is refused by name."""

SCOPE_ALERTS_READ = "pager.alerts.read"
PAGE_SIZE = 50
EVENT_HISTORY_MAX = 200
"""The most events an alert's detail answers (its newest)."""

_SERVICE_ID_MAX = row_id_ceiling(PagerService)
_KEY_ID_MAX = row_id_ceiling(IntegrationKey)
_ALERT_ID_MAX = row_id_ceiling(Alert)
_EVENT_ID_MAX = row_id_ceiling(PagerEvent)


class ServiceNotFound(LookupError):
    """No pager service (or key of it) with that id in the organization."""


register_exception_status(ServiceNotFound, 404, safe_detail=True)


class EventCompacted(LookupError):
    """An event of an alert that a compaction deleted: 404, saying so —
    its count is on the alert (``coalesced_count``), its row is gone."""


register_exception_status(EventCompacted, 404, safe_detail=True)


# ── Bodies ───────────────────────────────────────────────────────────────────


class PayloadIn(BaseModel):
    summary: str = VField(min_length=1, max_length=SUMMARY_MAX)
    source: str = VField(min_length=1, max_length=SHORT_TEXT_MAX)
    severity: Severity
    timestamp: datetime | None = None
    component: str = VField(default="", max_length=SHORT_TEXT_MAX)
    group: str = VField(default="", max_length=SHORT_TEXT_MAX)
    event_class: str = VField(default="", max_length=SHORT_TEXT_MAX, alias="class")
    custom_details: dict[str, JSONValue] = VField(default_factory=dict)


class EventIn(BaseModel):
    """One Events v2 event. ``routing_key`` was already read and verified by
    the key middleware (it may also come as Basic or a header)."""

    routing_key: str | None = VField(default=None, max_length=ROUTING_KEY_MAX)
    event_action: EventAction
    dedup_key: str | None = VField(default=None, min_length=1, max_length=DEDUP_KEY_MAX)
    payload: PayloadIn | None = None
    # When the source says it happened, for any action — beyond Events v2,
    # which gives an acknowledge or a resolve no time of its own. It orders
    # the event inside the skew bound (alert_fold); none: the receive instant.
    timestamp: datetime | None = None


class MappingChange(BaseModel):
    """A key's mapping: a preset by name, a document, or neither (clear)."""

    preset: str | None = VField(default=None, min_length=1, max_length=64)
    mapping: dict[str, JSONValue] | None = None


class PreviewIn(MappingChange):
    """A mapping (preset or document) and a payload to map with it."""

    body: JSONValue = None


class KeyIn(BaseModel):
    name: str = VField(default="", max_length=RESOURCE_KEY_NAME_MAX)


class RotateIn(BaseModel):
    overlap_seconds: int = VField(
        default=0, ge=0, le=int(MAX_ROTATION_OVERLAP.total_seconds())
    )


class AlertQuery(QueryParams):
    """GET /api/alerts — the filters; an empty value is no filter."""

    service_id: int | None = VField(default=None, ge=1, le=_SERVICE_ID_MAX)
    state: AlertState | None = None
    dedup_key: str | None = VField(default=None, min_length=1, max_length=DEDUP_KEY_MAX)


# ── Shapes ───────────────────────────────────────────────────────────────────


def alert_json(alert: Alert) -> JSONObject:
    return {
        "id": alert.id,
        "service_id": alert.service_id,
        "dedup_key": alert.dedup_key,
        "state": alert.state.value,
        "summary": alert.summary,
        "source": alert.source,
        "severity": None if alert.severity is None else alert.severity.value,
        "triggered_at": format_datetime(alert.valid_from),
        "acknowledged_at": _instant(alert.acknowledged_at),
        "resolved_at": _instant(alert.valid_until),
        "incident_id": alert.incident_id,
        "event_count": alert.event_count,
        "coalesced_count": alert.coalesced_count,
        "last_event_at": format_datetime(alert.last_event_at),
    }


def event_json(event: PagerEvent) -> JSONObject:
    return {
        "id": event.id,
        "action": event.action.value,
        "summary": event.summary,
        "received_at": format_datetime(event.received_at),
        "source_time": _instant(event.source_time),
        "effective_at": format_datetime(event.effective_at),
        "repeats": event.repeats,
        "suppressed": event.suppressed,
        "looped": event.looped,
        "origin": list(event.origin),
    }


def _instant(value: datetime | None) -> JSONValue:
    return None if value is None else format_datetime(value)


def sns_events(
    message: SnsMessage, mapping: dict[str, JSONValue] | None
) -> list[StatedEvent]:
    """A notification's events: its Message, when that is a JSON object, by
    the key's mapping — or by the ``cloudwatch`` preset when it is an alarm's
    state change; any other Message is one event of its own, named by its
    Subject and keyed by its MessageId."""
    try:
        parsed: JSONValue = fast_json_loads(message.message)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        if mapping is not None:
            return map_events(compile_mapping(mapping), parsed)
        if "AlarmName" in parsed and "NewStateValue" in parsed:
            return map_events(compile_mapping(CLOUDWATCH), parsed)
    subject = message.subject or message.message
    return [
        StatedEvent(
            EventAction.TRIGGER,
            f"sns.{message.message_id}"[:DEDUP_KEY_MAX],
            EventPayload(
                summary=shown_text(subject or "SNS notification", SUMMARY_MAX),
                source=shown_text(message.topic_arn, SHORT_TEXT_MAX),
                severity=Severity.WARNING,
                custom_details={
                    "message": message.message,
                    "subject": message.subject,
                    "topic_arn": message.topic_arn,
                },
            ),
            None,
        )
    ]


def _chosen(body: MappingChange) -> dict[str, JSONValue] | None:
    if body.preset is not None and body.mapping is not None:
        raise MappingRefused({"mapping": ["a preset or a mapping, not both"]})
    if body.preset is not None:
        return dict(preset(body.preset))
    return body.mapping


def key_json(key: IntegrationKey) -> JSONObject:
    return {
        "id": key.id,
        "service_id": key.service_id,
        "name": key.name,
        "key_prefix": key.key_prefix,
        "scopes": key.scopes,
        "is_active": key.is_active,
        "last_used_at": _instant(key.last_used_at),
        "mapped": key.mapping is not None,
        "created_at": _instant(key.created_at),
        "last_refused_at": _instant(key.last_refused_at),
        "last_refusal": key.last_refusal,
    }


async def _service(service_id: int) -> PagerService:
    if not 1 <= service_id <= _SERVICE_ID_MAX:
        raise ServiceNotFound(f"no service {service_id}")
    service = await PagerService.objects.using(get_db()).filter(id=service_id).first()
    if service is None:
        raise ServiceNotFound(f"no service {service_id}")
    return service


async def _key(service: PagerService, key_id: int) -> IntegrationKey:
    if not 1 <= key_id <= _KEY_ID_MAX:
        raise ServiceNotFound(f"no key {key_id}")
    key = (
        await IntegrationKey.objects.using(get_db())
        .filter(id=key_id, service_id=service.id)
        .first()
    )
    if key is None:
        raise ServiceNotFound(f"no key {key_id} of service {service.id}")
    return key


# ── Routes ───────────────────────────────────────────────────────────────────


INGEST_CEILING_PER_MINUTE = load_hyperpager_config().ingest_ceiling_per_minute

_ceiling_refusals = _tel_metrics.Counter(
    "hyperdjango_pager_ingest_ceiling_refused_total",
    "Events refused with 429: their service was past its ingest ceiling.",
)


async def _past_ceiling(key_id: int, *, events: int = 1) -> Response | None:
    """The 429 for an event past its service's ingest ceiling, or None.

    Counted per service by the platform's configured limiter
    (``RATE_LIMIT_BACKEND``: per process in memory, cluster-wide on the
    database backend): a storm is recorded up to the ceiling (row B14) and
    refused past it, with Retry-After, so a monitoring system backs off
    instead of losing events silently; another service is unaffected.
    """
    key = await IntegrationKey.objects.using(get_db()).filter(id=key_id).first()
    if key is None:
        return None  # record_event refuses it by name
    admission = await admit(
        f"pager.ingest:{key.service_id}", INGEST_CEILING_PER_MINUTE, 60, cost=events
    )
    if admission.allowed:
        return None
    _ceiling_refusals.inc()
    refused = Response.error(
        429, "this service is past its ingest ceiling; retry after the window"
    )
    refused.headers[RETRY_AFTER] = retry_after_value(admission.reset)
    return refused


def install_integration_routes(app: HyperApp) -> None:
    """Register ingest and the key routes on ``app``."""
    readers = (Require.org_member(), Require.org_scope(SCOPE_KEYS_READ))
    writers = (
        Require.org_member(),
        Require.any_of(*(Require.org_role(role) for role in WRITER_ROLES)),
        Require.org_scope(SCOPE_KEYS_WRITE),
    )

    @app.post("/v2/enqueue")
    @guard(
        resource_key(IntegrationKey),
        Require.org_member(),
        Require.org_scope(INGEST_SCOPE),
    )
    async def enqueue(request, event: EventIn):
        """Record one event for the service the integration key names."""
        key_id = request_resource_key_id(request, IntegrationKey)
        refused = await _past_ceiling(key_id)
        if refused is not None:
            return refused
        stated = event.payload
        row = await record_event(
            key_id,
            event.event_action,
            dedup_key=event.dedup_key,
            timestamp=event.timestamp,
            actor=actor_of(request),
            origin=parse_origin(request.headers.get(ORIGIN_HEADER, "")),
            payload=None
            if stated is None
            else EventPayload(
                summary=stated.summary,
                source=stated.source,
                severity=stated.severity,
                timestamp=stated.timestamp,
                component=stated.component,
                group=stated.group,
                event_class=stated.event_class,
                custom_details=stated.custom_details,
            ),
            db=get_db(),
        )
        return Response.json(
            {
                "status": "success",
                "message": "Event processed",
                "dedup_key": row.dedup_key,
            },
            status=202,
        )

    @app.post("/v2/alertmanager")
    @guard(
        resource_key(IntegrationKey),
        Require.org_member(),
        Require.org_scope(INGEST_SCOPE),
    )
    async def alertmanager(request, note: NotificationIn):
        """One Prometheus Alertmanager notification (webhook payload version
        4), its integration key as Basic password or bearer token: one event
        per alert (``services.hyperpager.alertmanager``), recorded in order.
        Counted against the ingest ceiling as its alerts."""
        key_id = request_resource_key_id(request, IntegrationKey)
        events = normalize(note)
        if events:
            refused = await _past_ceiling(key_id, events=len(events))
            if refused is not None:
                return refused
        origin = parse_origin(request.headers.get(ORIGIN_HEADER, ""))
        actor = actor_of(request)
        for event in events:
            await record_event(
                key_id,
                event.action,
                dedup_key=event.dedup_key,
                payload=event.payload,
                timestamp=event.timestamp,
                actor=actor,
                origin=origin,
                db=get_db(),
            )
        return Response.json({"status": "success", "events": len(events)}, status=202)

    @app.post("/v2/webhook")
    @guard(
        resource_key(IntegrationKey),
        Require.org_member(),
        Require.org_scope(INGEST_SCOPE),
    )
    async def webhook(request):
        """A source's own JSON, mapped to events by the integration key's
        declared mapping (``services.hyperpager.mapping``): 400 naming the
        event and field it cannot map, or when the key has no mapping.
        Counted against the ingest ceiling as its events."""
        key_id = request_resource_key_id(request, IntegrationKey)
        key = await IntegrationKey.objects.using(get_db()).filter(id=key_id).first()
        assert key is not None  # it authenticated this request
        if key.mapping is None:
            raise PayloadRefused(
                "mapping",
                "this key has no mapping: set one (PUT …/keys/{id}/mapping), or "
                "send Events v2 to /v2/enqueue",
            )
        events = map_events(compile_mapping(key.mapping), await request.json())
        if events:
            refused = await _past_ceiling(key_id, events=len(events))
            if refused is not None:
                return refused
        origin = parse_origin(request.headers.get(ORIGIN_HEADER, ""))
        actor = actor_of(request)
        recorded = [
            await record_event(
                key_id,
                event.action,
                dedup_key=event.dedup_key,
                payload=event.payload,
                timestamp=event.timestamp,
                actor=actor,
                origin=origin,
                db=get_db(),
            )
            for event in events
        ]
        return Response.json(
            {
                "status": "success",
                "events": len(recorded),
                "dedup_keys": [row.dedup_key for row in recorded],
            },
            status=202,
        )

    @app.post("/v2/sns")
    @guard(
        resource_key(IntegrationKey),
        Require.org_member(),
        Require.org_scope(INGEST_SCOPE),
    )
    async def sns(request):
        """An Amazon SNS delivery (the endpoint URL carries the integration
        key as its Basic password): every message's signature verified
        (``hyperdjango.sns``); a subscription confirmed by a recorded,
        retried visit to its SubscribeURL; a notification's events from its
        Message (``sns_events``). 403 for a signature that does not verify."""
        message = SnsMessage.from_json(await request.json())
        try:
            await sns_verify(message)
        except SnsSignatureInvalid:
            # An integration whose signature does not verify — misconfigured
            # or forged — is on the security trail the doctor reads (C15).
            await arecord_security_event(
                SecurityEvent.INVALID_TOKEN, request, detail="SNS signature"
            )
            raise
        key_id = request_resource_key_id(request, IntegrationKey)
        if message.type is SnsType.SUBSCRIPTION_CONFIRMATION:
            call = await sns_confirm(
                message, EntityRef("integration_key", key_id), db=get_db()
            )
            return Response.json(
                {"status": "confirming", "call_id": call.id}, status=202
            )
        if message.type is SnsType.UNSUBSCRIBE_CONFIRMATION:
            logger.info(
                "SNS topic {t} unsubscribed integration key {k}",
                t=message.topic_arn,
                k=key_id,
            )
            return Response.json({"status": "unsubscribed"}, status=202)
        key = await IntegrationKey.objects.using(get_db()).filter(id=key_id).first()
        assert key is not None  # it authenticated this request
        events = sns_events(message, key.mapping)
        refused = await _past_ceiling(key_id, events=len(events))
        if refused is not None:
            return refused
        origin = parse_origin(request.headers.get(ORIGIN_HEADER, ""))
        actor = actor_of(request)
        recorded = [
            await record_event(
                key_id,
                event.action,
                dedup_key=event.dedup_key,
                payload=event.payload,
                timestamp=event.timestamp,
                actor=actor,
                origin=origin,
                db=get_db(),
            )
            for event in events
        ]
        return Response.json(
            {
                "status": "success",
                "events": len(recorded),
                "dedup_keys": [row.dedup_key for row in recorded],
            },
            status=202,
        )

    @app.get("/api/mappings/presets")
    @guard(*readers)
    async def mapping_presets(request):
        """The mappings a key may take by name."""
        return Response.json({"presets": {k: dict(v) for k, v in PRESETS.items()}})

    @app.post("/api/mappings/preview")
    @guard(*readers)
    async def mapping_preview(request, body: PreviewIn):
        """What ``body.body`` would record under the mapping — nothing
        written. 400 naming what is wrong with the mapping or the payload."""
        document = _chosen(body)
        if document is None:
            raise MappingRefused({"mapping": ["name a preset or give a mapping"]})
        return Response.json({"events": preview(document, body.body)})

    @app.get("/api/services")
    @guard(Require.org_member(), Require.org_scope(SCOPE_SERVICES_READ))
    async def list_services(request):
        """The organization's pager services, by name."""
        services = (
            await PagerService.objects.using(get_db())
            .order_by("name")
            .limit(SERVICES_PAGE_MAX)
            .all()
        )
        return Response.json(
            {
                "results": [
                    {
                        "id": s.id,
                        "name": s.name,
                        "description": s.description,
                        "team_id": s.team_id,
                    }
                    for s in services
                ]
            }
        )

    alert_readers = (Require.org_member(), Require.org_scope(SCOPE_ALERTS_READ))

    @app.get("/api/alerts")
    @guard(*alert_readers)
    async def list_alerts(request, query: AlertQuery):
        """The organization's alerts, newest first, a cursor page at a time —
        of one service, in one state, when the query says."""
        qs = Alert.objects.using(get_db())
        if query.service_id is not None:
            qs = qs.filter(service_id=query.service_id)
        if query.state is not None:
            qs = qs.filter(state=query.state)
        if query.dedup_key is not None:
            qs = qs.filter(dedup_key=query.dedup_key)
        paginator = CursorPagination()
        paginator.page_size = PAGE_SIZE
        paginator.ordering = "-id"
        page = await paginator.paginate_queryset(qs, request)
        return paginator.get_paginated_response([alert_json(a) for a in page])

    @app.get("/api/alerts/{alert_id:int}")
    @guard(*alert_readers)
    async def alert_detail(request, alert_id: int):
        """One alert and its most recent events, in the order the fold reads
        them."""
        if not 1 <= alert_id <= _ALERT_ID_MAX:
            raise ServiceNotFound(f"no alert {alert_id}")
        alert = await Alert.objects.using(get_db()).filter(id=alert_id).first()
        if alert is None:
            raise ServiceNotFound(f"no alert {alert_id}")
        events = (
            await PagerEvent.objects.using(get_db())
            .filter(alert_id=alert.id)
            .order_by("-effective_at", "-id")
            .limit(EVENT_HISTORY_MAX)
            .all()
        )
        body = alert_json(alert)
        body["events"] = [event_json(e) for e in reversed(events)]
        return Response.json(body)

    @app.get("/api/alerts/{alert_id:int}/events/{event_id:int}/explain")
    @guard(*alert_readers)
    async def alert_event_explain(request, alert_id: int, event_id: int):
        """Why one of the alert's events was decided as it was: its recorded
        trace, decided again with the rules in force then
        (``services.hyperpager.explain``). An event a compaction deleted is
        the 404 that says so (``events.ALERT_HISTORY_MAX``)."""
        if not 1 <= alert_id <= _ALERT_ID_MAX:
            raise ServiceNotFound(f"no alert {alert_id}")
        alert = await Alert.objects.using(get_db()).filter(id=alert_id).first()
        if alert is None:
            raise ServiceNotFound(f"no alert {alert_id}")
        event = (
            await PagerEvent.objects.using(get_db()).filter(id=event_id).first()
            if 1 <= event_id <= _EVENT_ID_MAX
            else None
        )
        if event is None and (
            alert.compacted_min_id is not None
            and alert.compacted_max_id is not None
            and alert.compacted_min_id <= event_id <= alert.compacted_max_id
        ):
            raise EventCompacted(
                f"event {event_id} was compacted into alert {alert.id}: past "
                "its stored-history bound an open alert keeps only the settled "
                "events a refold reads, and counts the rest "
                f"(coalesced_count {alert.coalesced_count})"
            )
        if event is None or event.alert_id != alert.id:
            raise ServiceNotFound(f"no event {event_id} of alert {alert.id}")
        explained = await explain_trace(event.decision, event=event, db=get_db())
        return Response.json(
            {
                "alert_id": alert.id,
                "event": event_json(event),
                **explained_json(explained),
            }
        )

    @app.post("/api/services/{service_id:int}/keys")
    @guard(*writers)
    async def mint_key(request, service_id: int, body: KeyIn):
        """Mint an integration key for the service; the key is in this
        answer and nowhere else, ever."""
        service = await _service(service_id)
        minted = await IntegrationKey.mint(
            by=request.user.id,
            scopes=INGEST_SCOPE,
            name=body.name,
            service_id=service.id,
            db=get_db(),
        )
        out = key_json(minted.instance)
        out["key"] = minted.raw_key
        return Response.json(out, status=201)

    @app.get("/api/services/{service_id:int}/keys/{key_id:int}/mapping")
    @guard(*readers)
    async def get_key_mapping(request, service_id: int, key_id: int):
        key = await _key(await _service(service_id), key_id)
        return Response.json({"id": key.id, "mapping": key.mapping})

    @app.put("/api/services/{service_id:int}/keys/{key_id:int}/mapping")
    @guard(*writers)
    async def put_key_mapping(
        request, service_id: int, key_id: int, body: MappingChange
    ):
        """Set the key's mapping (a preset's document is copied in, so a
        later preset change does not move a key), or clear it. 400 naming
        every place a document is wrong."""
        key = await _key(await _service(service_id), key_id)
        document = _chosen(body)
        if document is not None:
            compile_mapping(document)
        await (
            IntegrationKey.objects.using(get_db())
            .filter(id=key.id)
            .update(mapping=document)
        )
        return Response.json({"id": key.id, "mapping": document})

    @app.get("/api/services/{service_id:int}/keys")
    @guard(*readers)
    async def list_keys(request, service_id: int):
        """The service's keys, newest first — never a key itself."""
        service = await _service(service_id)
        keys = (
            await IntegrationKey.objects.using(get_db())
            .filter(service_id=service.id)
            .order_by("-id")
            .limit(IntegrationKey.max_active_per_tenant)
            .all()
        )
        return Response.json({"results": [key_json(k) for k in keys]})

    @app.post("/api/services/{service_id:int}/keys/{key_id:int}/rotate")
    @guard(*writers)
    async def rotate_key(request, service_id: int, key_id: int, body: RotateIn):
        """A new key for the same service; the replaced one keeps working
        for ``overlap_seconds`` (0: it stops now)."""
        key = await _key(await _service(service_id), key_id)
        rotated = await IntegrationKey.rotate(
            key.id, overlap=timedelta(seconds=body.overlap_seconds), db=get_db()
        )
        if rotated is None:
            raise ServiceNotFound(f"key {key_id} is revoked")
        return Response.json(
            {
                "id": rotated.key_id,
                "key": rotated.raw_key,
                "previous_valid_until": _instant(rotated.previous_valid_until),
            }
        )

    @app.delete("/api/services/{service_id:int}/keys/{key_id:int}")
    @guard(*writers)
    async def revoke_key(request, service_id: int, key_id: int):
        """Revoke the key: it stops authenticating now."""
        key = await _key(await _service(service_id), key_id)
        await IntegrationKey.revoke(key.id, db=get_db())
        return Response.json({"id": key.id, "revoked": True})


__all__ = [
    "EventCompacted",
    "SCOPE_KEYS_READ",
    "SCOPE_KEYS_WRITE",
    "install_integration_routes",
]
