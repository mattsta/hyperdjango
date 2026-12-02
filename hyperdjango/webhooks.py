"""Outbound webhooks: signed event deliveries to URLs other systems registered.

A service that tells another system something ("your batch finished", "this
invoice was paid") needs the same machinery every time, and each piece is easy
to get subtly wrong on its own: a send inline on the request loses the event
when the receiver is down; a retry loop in process memory loses it on restart;
an unsigned body lets anyone forge one; a receiver URL fetched as given reaches
the cloud metadata service or the database on localhost. This module is that
machinery once.

The pieces:

* :class:`WebhookEndpoint` (``hyper_webhook_endpoints``) — a URL an owner
  registered, the event types it wants (rows of
  ``hyper_webhook_endpoint_event_types``; none listed = every type), the
  values of its events' data it accepts (rows of
  ``hyper_webhook_endpoint_filters``, one typed value each), an active
  flag, and its signing secret, encrypted at rest (``EncryptedField``, keyed
  by ``SECRET_KEY``) and never in ``to_dict()``. :func:`rotate_secret` makes a
  new secret current and keeps the old one signing beside it for an overlap,
  so a receiver can switch keys without dropping a delivery.
* :class:`WebhookDelivery` (``hyper_webhook_deliveries``) — the outbox: one
  row per (endpoint, event id), unique, so emitting the same event id twice
  delivers it once. The body is stored as the exact bytes that are signed and
  sent, and never rewritten; the row's other columns are its dispatch state.
* :class:`WebhookAttempt` (``hyper_webhook_attempts``) — one row per attempt,
  appended and never updated: outcome, HTTP status, duration, the address the
  request went to, and a bounded excerpt of what the receiver answered.

The verbs: :func:`register_event_type` declares an event type once;
:func:`create_endpoint` / :func:`rotate_secret` / :func:`set_endpoint_active` /
:func:`delete_endpoint` manage an owner's endpoints; :func:`emit` writes the
deliveries of one event IN THE CALLER'S TRANSACTION together with a job per
delivery (:class:`~hyperdjango.webhooks_jobs.AttemptDelivery` on the
:class:`~hyperdjango.jobs.queue.JobQueue` given to :func:`install_webhooks`), so an
event is sent if and only if the transaction that produced it commits;
:class:`WebhookDeadLetters` sends dead letters again and :func:`redeliver`
any finished delivery (``hyper webhooks dead-letters list|retry``, ``hyper
webhooks redeliver``); :func:`run_due` attempts everything due now.

**Retries.** A failed attempt (a non-2xx answer, a timeout, a connection or
TLS failure, a malformed response) is retried after a delay that doubles from
``WEBHOOK_RETRY_BASE_SECONDS`` up to ``WEBHOOK_RETRY_MAX_SECONDS``, drawn from
``[nominal, 1.5 * nominal)`` so a receiver that comes back is not hit by every
delivery at the same instant. After ``WEBHOOK_MAX_ATTEMPTS`` attempts the
delivery is a dead letter (state ``dead_lettered``). A ``410 Gone`` answer means the
receiver retired the URL: the endpoint is disabled, its queued and retrying deliveries are
cancelled, and a :class:`~hyperdjango.security.SecurityEvent` is recorded.

**At least once.** Each attempt is taken under a lease on the delivery row
(stamped and compared on the database's clock, never a worker's), and every
write of its outcome is fenced on the lease token, so two workers never send
one attempt. A worker lost mid-send leaves the lease to lapse and the attempt
is made again — which means a receiver can see one event twice, and must
deduplicate on the ``Hyper-Webhook-Id`` header (the event id). Nothing is
left ``sending`` for good: a failure of this platform's own after the claim
is recorded as an ``error`` attempt (retried, then dead-lettered); a task
whose attempt is held under a live lease queues itself again for the lease's
end rather than reporting success; and :func:`sweep_stuck`, run by the
queue's idle workers every ``WEBHOOK_SWEEP_INTERVAL_SECONDS``, puts a lapsed
``sending`` row back to ``retrying`` and gives a waiting row whose job was
lost a new one. Each job carries the delivery's redelivery generation, so a
job queued before a cancel and :func:`redeliver` does nothing afterwards.

**Signatures.** Every request carries ``Hyper-Signature: t=<unix seconds>,
v1=<hex>[,v1=<hex>]``, each ``v1`` an HMAC-SHA256 over ``"<t>." + body`` under
one of the endpoint's live secrets (two during a rotation). A receiver checks
it with :class:`WebhookVerifier`, which refuses a timestamp more than
``WEBHOOK_SIGNATURE_TOLERANCE_SECONDS`` from its own clock either way: the
replay window. Inside the window a captured request can be replayed verbatim,
which is why the receiver deduplicates on the event id.

**Targets.** A URL must be https (plain http only with the development
setting ``WEBHOOK_ALLOW_HTTP``), carry no credentials or fragment, and be
plain ASCII. Its host is resolved and EVERY address must be public — loopback,
private, link-local (the metadata address), reserved, multicast, CGNAT and
unspecified addresses are refused (:func:`hyperdjango.net.ip_is_blocked`),
except networks the development setting ``WEBHOOK_ALLOWED_PRIVATE_NETWORKS``
lets through; cloud metadata addresses are refused whatever it says. This
happens at registration AND at every send, and the send connects to the very
address it judged (TLS still verifies the certificate against the host name),
so a name that re-resolves to an internal address between the check and the
connect — DNS rebinding — cannot redirect the request. Redirects are never
followed. The whole attempt, from name resolution to the response head, is
bounded by ``WEBHOOK_TIMEOUT_SECONDS``; the response is read to its head and at
most a short excerpt of its body.

``hyper doctor`` (category ``webhooks``) reports dead letters, endpoints that
keep failing, and development target settings left on in production.

Usage::

    from hyperdjango.audit import EntityRef
    from hyperdjango.webhooks import (
        WebhookEventType, create_endpoint, emit, install_webhooks,
        register_event_type,
    )

    register_event_type(WebhookEventType("batch.completed", "A batch finished"))
    install_webhooks(queue)            # a JobQueue; queue.install(app) runs its workers

    created = await create_endpoint(
        EntityRef("org", org.id), "https://hooks.example.com/in",
        event_types=["batch.completed"],
    )
    created.secret                     # shown to the owner once

    async with db.transaction():
        batch.status = "done"
        await batch.save()
        await emit(EntityRef("org", org.id), "batch.completed",
                   {"batch_id": batch.id}, event_id=f"batch-{batch.id}")
"""

import asyncio
import ipaddress
import re
import socket
import ssl
import sys
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import ClassVar
from urllib.parse import urlsplit

from hyperdjango import deadletters
from hyperdjango.audit import Actor, EntityRef
from hyperdjango.backoff import exponential, spread
from hyperdjango.clock import utc_now
from hyperdjango.conf import get_setting
from hyperdjango.constraints import Check
from hyperdjango.database import Database, get_db
from hyperdjango.deadletters import MAX_BATCH, ListOrder, RetryOutcome, outcome_of
from hyperdjango.digits import ascii_digits
from hyperdjango.enums import StrEnum
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import Q
from hyperdjango.extensions import Registry
from hyperdjango.fields import EncryptedField, create_field
from hyperdjango.immortal import pin_class
from hyperdjango.immortal_compat import immortal
from hyperdjango.locks import locked_key
from hyperdjango.logging import logger
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Index, Model
from hyperdjango.native import fast_json_loads, json_dumps_bind
from hyperdjango.native._crypto import (
    generate_token,
    hmac_sha256_hex,
    hmac_sha256_verify,
    signing_key,
    token_hex,
)
from hyperdjango.net import ip_is_blocked, ipv4_literal_candidates
from hyperdjango.pgtypes import INTEGER_COLUMN_RANGES
from hyperdjango.query import QuerySet
from hyperdjango.queueing import Queue
from hyperdjango.retention import Retention
from hyperdjango.security import SecurityEvent, arecord_security_event
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.telemetry.carry import with_traceparent
from hyperdjango.types import JSONValue
from hyperdjango.validation.core.coercion import format_datetime
from hyperdjango.write_authority import authority_objects
lazy from hyperdjango.jobs.queue import JobQueue, job_name_of
lazy from hyperdjango.webhooks_jobs import (
    ATTEMPT_JOB_ATTEMPTS,
    ATTEMPT_JOB_RETRY_DELAY_SECONDS,
    AttemptDelivery,
)

__all__ = [
    "FilterValue",
    "MAX_FILTER_KEYS",
    "MAX_FILTER_TEXT",
    "MAX_FILTER_VALUES",
    "AttemptOutcome",
    "CreatedEndpoint",
    "EndpointSubscription",
    "EventFields",
    "FilterKind",
    "DeliveryState",
    "Emitted",
    "MalformedResponse",
    "PinnedConnection",
    "ResolvedTarget",
    "ResponseHead",
    "Resolver",
    "TargetPolicy",
    "VerifiedWebhook",
    "WEBHOOK_MODELS",
    "WebhookAttempt",
    "WebhookDelivery",
    "WebhookEndpoint",
    "WebhookEndpointEventType",
    "WebhookEndpointFilter",
    "WebhookEndpointLimitError",
    "WebhookEndpointNotFound",
    "WebhookEventType",
    "WebhookPayloadTooLarge",
    "WebhookSignatureError",
    "WebhookTargetRefused",
    "WebhookTargetUnresolved",
    "WebhookVerifier",
    "WebhooksNotInstalled",
    "attempt_delivery",
    "attempts_for",
    "backoff_delay",
    "connect_pinned",
    "create_endpoint",
    "WebhookDeadLetters",
    "delete_endpoint",
    "delivery_lease_seconds",
    "deliveries_for",
    "emit",
    "endpoint_subscriptions",
    "endpoints_for",
    "install_webhooks",
    "read_response_head",
    "redeliver",
    "register_event_type",
    "registered_event_types",
    "resolve_target",
    "rotate_secret",
    "run_due",
    "set_endpoint_active",
    "set_endpoint_filters",
    "delete_owner_endpoints",
    "sign_payload",
    "signature_header",
    "SweepResult",
    "sweep_stuck",
    "system_resolver",
]

#: The request headers a delivery carries, as a receiver reads them.
SIGNATURE_HEADER = "Hyper-Signature"
EVENT_ID_HEADER = "Hyper-Webhook-Id"
EVENT_TYPE_HEADER = "Hyper-Webhook-Event"
ATTEMPT_HEADER = "Hyper-Webhook-Attempt"

#: The prefix of every secret this module mints, so one found in a log or a
#: paste reads as what it is.
SECRET_PREFIX = "whsec_"

#: The longest URL an endpoint may register.
MAX_URL_LENGTH = 2048
#: The longest event id (the idempotency key) and its alphabet.
MAX_EVENT_ID_LENGTH = 128
_EVENT_ID = immortal(re.compile(r"[A-Za-z0-9._:\-]{1,128}\Z"))
#: Event type names: lowercase dotted, like notification kinds.
_EVENT_TYPE = immortal(re.compile(r"[a-z][a-z0-9_.]{0,63}\Z"))
_OWNER_TYPE = immortal(re.compile(r"[a-z][a-z0-9_.]{0,63}\Z"))
#: How many event types one endpoint may list.
MAX_EVENT_TYPES_PER_ENDPOINT = 64
#: An endpoint's filters: how many keys, how many accepted values per key,
#: and the longest text value. A key names a top-level field of an event's
#: ``data``; an event reaches the endpoint only when, for EVERY key, its
#: ``data`` holds that field with one of the accepted values (a field the
#: event lacks matches nothing).
MAX_FILTER_KEYS = 8
MAX_FILTER_VALUES = 64
MAX_FILTER_TEXT = 256
_FILTER_KEY = immortal(re.compile(r"[a-z][a-z0-9_]{0,63}\Z"))

type FilterValue = str | int | bool
#: An integer filter value is a BIGINT column's.
_BIGINT_LOW, _BIGINT_HIGH = INTEGER_COLUMN_RANGES["BIGINT"]
#: :meth:`EventFields.params`: (event, field, value) arrays for text, then
#: integer, then boolean fields.
type EventFieldBinds = tuple[
    list[int],
    list[str],
    list[str],
    list[int],
    list[str],
    list[int],
    list[int],
    list[str],
    list[bool],
]
#: The longest endpoint description.
MAX_DESCRIPTION_LENGTH = 200
#: The longest signature header a verifier parses, and how many signatures in
#: it: two live secrets is the most a sender emits; the bound is slack for a
#: receiver behind another rotation of its own.
MAX_SIGNATURE_HEADER_LENGTH = 1024
MAX_SIGNATURES = 8
#: One ``v1`` value: the hex HMAC-SHA256, as :func:`sign_payload` writes it.
_V1_SIGNATURE = immortal(re.compile(r"[0-9a-f]{64}\Z"))
#: The longest overlap a rotation may keep the previous secret signing.
MAX_ROTATION_OVERLAP = timedelta(days=30)

#: Addresses refused as a webhook target whatever the development allowlist
#: says: the instance-metadata services of the major clouds. A leaked IAM
#: credential is not a development convenience.
_METADATA_ADDRESSES: frozenset[str] = frozenset(
    {
        "169.254.169.254",  # AWS, GCP, Azure, OpenStack, DigitalOcean
        "169.254.170.2",  # AWS ECS task metadata
        "169.254.170.23",  # AWS EKS Pod Identity agent
        "fd00:ec2::254",  # AWS IPv6
        "fd00:ec2::23",  # AWS EKS Pod Identity agent, IPv6
        "100.100.100.200",  # Alibaba Cloud
        "168.63.129.16",  # Azure WireServer (also blocked by net.ip_is_blocked)
    }
)

# Response parsing bounds: a receiver is as hostile as any client.
_LINE_LIMIT = 8192
_MAX_HEADER_LINES = 100
_MAX_INTERIM_RESPONSES = 4
_EXCERPT_BYTES = 512
_MAX_ERROR_LENGTH = 500
_STATUS_LINE = immortal(
    re.compile(rb"HTTP/1\.[01] ([1-5][0-9]{2})(?: [^\r\n]*)?\r\n\Z")
)
_USER_AGENT = "hyperdjango-webhooks/1"

#: Seconds added to a claim's lease beyond the attempt's own timeout: the
#: outcome's database writes happen inside the lease too.
_LEASE_MARGIN_SECONDS = 30.0


# ── Errors ──────────────────────────────────────────────────────────────────


class WebhooksNotInstalled(RuntimeError):
    """:func:`emit` or :func:`redeliver` before :func:`install_webhooks`."""


class WebhookTargetRefused(ValueError):
    """A webhook URL is not a target this platform will send to.

    The message says why: the scheme, credentials in the URL, a non-ASCII or
    malformed URL, or a host that is (or resolves to) a non-public address.
    """


class WebhookTargetUnresolved(WebhookTargetRefused):
    """A webhook URL's host did not resolve (refused at registration; a
    retryable transport failure at send)."""


class WebhookPayloadTooLarge(ValueError):
    """An event body larger than ``WEBHOOK_MAX_PAYLOAD_BYTES``."""


class WebhookEndpointNotFound(LookupError):
    """No endpoint with that id belongs to that owner."""


class WebhookEndpointLimitError(ValueError):
    """An owner already has ``WEBHOOK_MAX_ENDPOINTS_PER_OWNER`` endpoints."""


class WebhookSignatureError(ValueError):
    """A received webhook did not verify. ``reason`` says which check failed."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# What an endpoint verb's refusal answers over HTTP, for an application that
# exposes the verbs on its own routes. A refused target is answered 400 with
# the generic detail: its message says what the host resolved to, and handing
# that back would make registration a probe of the server's internal name
# resolution (the refusal is recorded as a security event for the operator).
register_exception_status(WebhookTargetRefused, 400)
register_exception_status(WebhookEndpointNotFound, 404, safe_detail=True)
register_exception_status(WebhookEndpointLimitError, 409, safe_detail=True)


# ── States ──────────────────────────────────────────────────────────────────


class DeliveryState(StrEnum):
    """Where one delivery is.

    ``queued`` → ``sending`` → ``delivered`` | ``retrying`` → … |
    ``dead_lettered`` |
    ``gone`` (the receiver answered 410) | ``cancelled`` (its endpoint was
    disabled or deleted before it went out). A ``sending`` row whose lease has
    lapsed belonged to a worker that was lost, and is attempted again.
    """

    QUEUED = deadletters.QUEUED
    SENDING = "sending"
    RETRYING = "retrying"
    DELIVERED = "delivered"
    DEAD_LETTERED = deadletters.DEAD_LETTERED
    GONE = "gone"
    CANCELLED = "cancelled"


#: The states a delivery never leaves on its own (only :func:`redeliver` does).
FINISHED_STATES: frozenset[DeliveryState] = frozenset(
    {
        DeliveryState.DELIVERED,
        DeliveryState.DEAD_LETTERED,
        DeliveryState.GONE,
        DeliveryState.CANCELLED,
    }
)


class AttemptOutcome(StrEnum):
    """What one attempt came to."""

    #: A 2xx answer.
    SUCCESS = "success"
    #: Any other status but 410 — retried.
    HTTP_ERROR = "http_error"
    #: 410 Gone: the endpoint is disabled, the delivery is not retried.
    GONE = "gone"
    #: The attempt did not finish within ``WEBHOOK_TIMEOUT_SECONDS`` — retried.
    TIMEOUT = "timeout"
    #: Name resolution, connect, TLS or a malformed response — retried.
    TRANSPORT_ERROR = "transport_error"
    #: The target resolved to an address this platform does not send to — the
    #: delivery is dead-lettered at once, the endpoint is disabled (every later event
    #: would be refused the same way), and a security event is recorded.
    REFUSED = "refused"
    #: This platform could not make the attempt — the endpoint row could not
    #: be read (a secret that no longer decrypts under any key), a failure
    #: before anything was sent. Recorded like any failure, so it is retried
    #: and then dead-lettered rather than leaving the delivery ``sending``.
    ERROR = "error"


class FilterKind(StrEnum):
    """Which typed column of a filter row holds its accepted value."""

    TEXT = "text"
    INTEGER = "integer"
    BOOLEAN = "boolean"


_RETRYABLE: frozenset[AttemptOutcome] = frozenset(
    {
        AttemptOutcome.HTTP_ERROR,
        AttemptOutcome.TIMEOUT,
        AttemptOutcome.TRANSPORT_ERROR,
        AttemptOutcome.ERROR,
    }
)


# ── Event types ─────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class WebhookEventType:
    """One kind of event an application delivers.

    ``name`` is what deliveries and endpoint subscriptions store
    (``service.event``); ``label`` is what a settings page shows.
    """

    name: str
    label: str

    def __post_init__(self) -> None:
        if not _EVENT_TYPE.match(self.name):
            raise ValueError(
                f"WebhookEventType name {self.name!r}: a lowercase dotted name "
                "of at most 64 characters (letters, digits, '_', '.'), "
                "starting with a letter"
            )
        if not self.label:
            raise ValueError(f"WebhookEventType {self.name!r} needs a label")


_event_types: Registry[str, WebhookEventType] = Registry(
    subject="webhook event type", call="register_event_type"
)


def register_event_type(
    event_type: WebhookEventType, *, replace: bool = False
) -> WebhookEventType:
    """Declare ``event_type``. Declaring the same one twice is a no-op."""
    return _event_types.register(event_type.name, event_type, replace=replace)


def registered_event_types() -> list[WebhookEventType]:
    """Every declared event type, by name."""
    return [t for _, t in sorted(_event_types.snapshot().items())]


def _declared(name: str) -> WebhookEventType:
    found = _event_types.get(name)
    if found is None:
        raise LookupError(
            f"webhook event type {name!r} is not declared; register_event_type("
            f"WebhookEventType({name!r}, ...)) at import"
        )
    return found


# ── Tables ──────────────────────────────────────────────────────────────────

_AUTHORITY = "hyperdjango.webhooks"


def _retention_window() -> timedelta:
    return timedelta(days=int(get_setting("WEBHOOK_RETENTION_DAYS")))


class WebhookEndpoint(TimestampMixin, Model):
    """A URL one owner registered to receive events. Written by this module only.

    What it subscribes to is rows of their own tables, which :func:`emit`
    filters on: :class:`WebhookEndpointEventType` (none: every declared type)
    and :class:`WebhookEndpointFilter`; :func:`endpoint_subscriptions` reads
    them back as an :class:`EndpointSubscription`. ``secret`` signs every
    delivery; during a rotation ``previous_secret`` signs beside it until
    ``previous_secret_expires_at``. Both are encrypted at rest and excluded from
    ``to_dict()``. ``consecutive_failures`` counts failed attempts since the
    last success — what ``hyper doctor`` reads to call an endpoint failing.
    """

    class Meta:
        table = "hyper_webhook_endpoints"
        write_authority = _AUTHORITY
        indexes = [
            Index(
                fields=("owner_type", "owner_id"), name="idx_webhook_endpoints_owner"
            ),
        ]

    id: int = Field(primary_key=True, auto=True)
    owner_type: str = Field(min_length=1, max_length=64)
    owner_id: int = Field(db_type="BIGINT")
    url: str = Field(min_length=1, max_length=MAX_URL_LENGTH)
    description: str = Field(default="", max_length=MAX_DESCRIPTION_LENGTH)
    is_active: bool = Field(default=True)
    # "" while active; why it stopped otherwise ("gone": the receiver answered
    # 410; "refused": its URL now resolves to an address this platform does
    # not send to; "owner": the owner switched it off).
    disabled_reason: str = Field(default="", max_length=32)
    disabled_at: datetime | None = Field(default=None)
    secret: str = create_field(EncryptedField(), exclude=True)
    previous_secret: str | None = create_field(
        EncryptedField(), default=None, exclude=True
    )
    previous_secret_expires_at: datetime | None = Field(default=None)
    consecutive_failures: int = Field(default=0)
    last_success_at: datetime | None = Field(default=None)
    last_failure_at: datetime | None = Field(default=None)

    @property
    def owner(self) -> EntityRef:
        return EntityRef(self.owner_type, self.owner_id)

    def signing_secrets(self, at: datetime) -> tuple[str, ...]:
        """The secrets that sign a delivery sent at ``at``: the current one,
        and the previous one while its overlap lasts."""
        previous = self.previous_secret
        expires = self.previous_secret_expires_at
        if previous and expires is not None and at < expires:
            return (self.secret, previous)
        return (self.secret,)


class WebhookEndpointEventType(TimestampMixin, Model):
    """One event type an endpoint subscribes to. An endpoint with none
    subscribes to every declared type. Written by this module only."""

    class Meta:
        table = "hyper_webhook_endpoint_event_types"
        write_authority = _AUTHORITY
        # One subscription per type; the unique index is also emit()'s probe
        # (endpoint, type) and its "subscribes to any listed type" check.
        unique_together = [("endpoint_id", "event_type")]

    id: int = Field(primary_key=True, auto=True, big=True)
    endpoint_id: int = Field(foreign_key=WebhookEndpoint, on_delete="CASCADE")
    event_type: str = Field(min_length=1, max_length=64)


_TEXT, _INTEGER, _BOOLEAN = FilterKind.TEXT, FilterKind.INTEGER, FilterKind.BOOLEAN


class WebhookEndpointFilter(TimestampMixin, Model):
    """One value an endpoint accepts for one top-level field of an event's
    ``data``. An event reaches the endpoint only when, for EVERY field the
    endpoint has rows for, its ``data`` holds that field with one of the
    accepted values (a field the event lacks matches nothing). The value is
    in the column its ``kind`` names, the other two NULL. Rows are read back
    in ``id`` order — the order the values were given. Written by this module
    only."""

    class Meta:
        table = "hyper_webhook_endpoint_filters"
        write_authority = _AUTHORITY
        indexes = [
            Index(
                fields=("endpoint_id", "field_name"),
                name="idx_webhook_endpoint_filters_field",
            ),
        ]
        constraints = [
            Check(
                "hyper_webhook_endpoint_filters_one_value",
                Q(
                    kind=_TEXT.value,
                    text_value__isnull=False,
                    int_value__isnull=True,
                    bool_value__isnull=True,
                )
                | Q(
                    kind=_INTEGER.value,
                    text_value__isnull=True,
                    int_value__isnull=False,
                    bool_value__isnull=True,
                )
                | Q(
                    kind=_BOOLEAN.value,
                    text_value__isnull=True,
                    int_value__isnull=True,
                    bool_value__isnull=False,
                ),
            ),
        ]

    id: int = Field(primary_key=True, auto=True, big=True)
    endpoint_id: int = Field(foreign_key=WebhookEndpoint, on_delete="CASCADE")
    field_name: str = Field(min_length=1, max_length=64)
    kind: FilterKind = Field()
    text_value: str | None = Field(default=None, max_length=MAX_FILTER_TEXT)
    int_value: int | None = Field(default=None, db_type="BIGINT")
    bool_value: bool | None = Field(default=None)

    @property
    def value(self) -> FilterValue:
        """The accepted value, from the column ``kind`` names."""
        match self.kind:
            case FilterKind.TEXT if self.text_value is not None:
                return self.text_value
            case FilterKind.INTEGER if self.int_value is not None:
                return self.int_value
            case FilterKind.BOOLEAN if self.bool_value is not None:
                return self.bool_value
        raise ValueError(
            f"webhook filter row {self.id}: kind {self.kind!r} with no value in "
            "its column"
        )


class WebhookDelivery(TimestampMixin, Model):
    """One event bound for one endpoint: the outbox row.

    ``(endpoint_id, event_id)`` is unique — the idempotency key. ``body`` is the
    exact text signed and sent, written once. The rest is dispatch state,
    written by this module under the row's lease (``lease_token``).
    """

    class Meta:
        table = "hyper_webhook_deliveries"
        write_authority = (_AUTHORITY, "hyperdjango.retention")
        unique_together = [("endpoint_id", "event_id")]
        retention = Retention(
            keep=_retention_window,
            field="finished_at",
            where=Q(state__in=[s.value for s in FINISHED_STATES]),
        )
        indexes = [
            Index(
                fields=("next_attempt_at", "id"),
                where="state IN ('queued', 'retrying', 'sending')",
                name="idx_webhook_deliveries_due",
            ),
            Index(
                fields=("finished_at",),
                where="state = 'dead_lettered'",
                name="idx_webhook_deliveries_dead",
            ),
            Index(
                fields=("endpoint_id", "-id"), name="idx_webhook_deliveries_endpoint"
            ),
        ]

    id: int = Field(primary_key=True, auto=True, big=True)
    endpoint_id: int = Field(foreign_key=WebhookEndpoint, on_delete="CASCADE")
    event_id: str = Field(min_length=1, max_length=MAX_EVENT_ID_LENGTH)
    event_type: str = Field(min_length=1, max_length=64)
    body: str = Field()
    state: DeliveryState = Field(default=DeliveryState.QUEUED)
    # Attempts made and recorded; the attempt in flight is attempts + 1.
    attempts: int = Field(default=0)
    next_attempt_at: datetime = Field()
    lease_token: str = Field(default="", max_length=64)
    lease_until: datetime | None = Field(default=None)
    last_status: int | None = Field(default=None)
    last_error: str = Field(default="", max_length=_MAX_ERROR_LENGTH)
    finished_at: datetime | None = Field(default=None)
    # How many times an operator put it back in the outbox.
    redeliveries: int = Field(default=0)


class WebhookAttempt(TimestampMixin, Model):
    """One attempt at one delivery. Appended, never updated."""

    class Meta:
        table = "hyper_webhook_attempts"
        write_authority = _AUTHORITY
        indexes = [
            Index(
                fields=("delivery_id", "attempt"), name="idx_webhook_attempts_delivery"
            ),
        ]

    id: int = Field(primary_key=True, auto=True, big=True)
    delivery_id: int = Field(foreign_key=WebhookDelivery, on_delete="CASCADE")
    attempt: int = Field()
    outcome: AttemptOutcome = Field()
    status_code: int | None = Field(default=None)
    duration_ms: int = Field(default=0)
    # The address the request went to — the one the target check judged.
    address: str = Field(default="", max_length=64)
    error: str = Field(default="", max_length=_MAX_ERROR_LENGTH)
    response_excerpt: str = Field(default="", max_length=_EXCERPT_BYTES * 2)


WEBHOOK_MODELS: tuple[type[Model], ...] = (
    WebhookEndpoint,
    WebhookEndpointEventType,
    WebhookEndpointFilter,
    WebhookDelivery,
    WebhookAttempt,
)

_endpoint_writes = authority_objects(WebhookEndpoint, sys.modules[__name__])
_event_type_writes = authority_objects(WebhookEndpointEventType, sys.modules[__name__])
_filter_writes = authority_objects(WebhookEndpointFilter, sys.modules[__name__])


@dataclass(frozen=True, slots=True)
class EndpointSubscription:
    """What one endpoint receives, read back from its rows: the event types
    it lists (empty: every declared type) and, by top-level field of an
    event's ``data``, the values it accepts (empty: no narrowing)."""

    event_types: tuple[str, ...]
    filters: frozendict[str, tuple[FilterValue, ...]]


_NO_SUBSCRIPTION = EndpointSubscription((), frozendict())


def _filter_row(
    endpoint_id: int, field_name: str, value: FilterValue
) -> WebhookEndpointFilter:
    """One accepted value as its row, in the column its kind names."""
    match value:
        case bool():
            return WebhookEndpointFilter(
                endpoint_id=endpoint_id,
                field_name=field_name,
                kind=FilterKind.BOOLEAN,
                bool_value=value,
            )
        case int():
            return WebhookEndpointFilter(
                endpoint_id=endpoint_id,
                field_name=field_name,
                kind=FilterKind.INTEGER,
                int_value=value,
            )
        case _:
            return WebhookEndpointFilter(
                endpoint_id=endpoint_id,
                field_name=field_name,
                kind=FilterKind.TEXT,
                text_value=value,
            )


async def _write_subscription(
    handle: Database,
    endpoint_id: int,
    event_types: Sequence[str] | None,
    filters: Mapping[str, Sequence[FilterValue]] | None,
) -> None:
    """Replace the endpoint's event-type rows (``event_types`` given) and
    filter rows (``filters`` given), inside the caller's transaction."""
    if event_types is not None:
        await _event_type_writes.using(handle).filter(endpoint_id=endpoint_id).delete()
        if event_types:
            await _event_type_writes.using(handle).bulk_create(
                [
                    WebhookEndpointEventType(endpoint_id=endpoint_id, event_type=name)
                    for name in event_types
                ]
            )
    if filters is not None:
        await _filter_writes.using(handle).filter(endpoint_id=endpoint_id).delete()
        # bounded: MAX_FILTER_KEYS fields of MAX_FILTER_VALUES values each,
        # checked by _checked_filters
        rows = [
            _filter_row(endpoint_id, field_name, value)
            for field_name, values in filters.items()
            for value in values
        ]
        if rows:
            await _filter_writes.using(handle).bulk_create(rows)


async def endpoint_subscriptions(
    endpoints: Sequence[WebhookEndpoint], *, db: Database | None = None
) -> dict[int, EndpointSubscription]:
    """Each endpoint's :class:`EndpointSubscription`, by endpoint id — two
    queries for the lot."""
    ids = [endpoint.id for endpoint in endpoints]
    if not ids:
        return {}
    handle = get_db() if db is None else db
    types: dict[int, list[str]] = {i: [] for i in ids}
    for row in (
        await WebhookEndpointEventType.objects.using(handle)
        .filter(endpoint_id__in=ids)
        .order_by("id")
        .all()
    ):
        types[row.endpoint_id].append(row.event_type)
    filters: dict[int, dict[str, list[FilterValue]]] = {i: {} for i in ids}
    for row in (
        await WebhookEndpointFilter.objects.using(handle)
        .filter(endpoint_id__in=ids)
        .order_by("id")
        .all()
    ):
        filters[row.endpoint_id].setdefault(row.field_name, []).append(row.value)
    return {
        i: EndpointSubscription(
            tuple(types[i]),
            frozendict({k: tuple(v) for k, v in filters[i].items()}),
        )
        if types[i] or filters[i]
        else _NO_SUBSCRIPTION
        for i in ids
    }


# ── Metrics ─────────────────────────────────────────────────────────────────

_attempts_total = _tel_metrics.CounterVec(
    "hyperdjango_webhook_attempts_total",
    "Webhook delivery attempts, by outcome (success, http_error, gone, "
    "timeout, transport_error, refused, error).",
    label_names=("outcome",),
)
_deliveries_total = _tel_metrics.CounterVec(
    "hyperdjango_webhook_deliveries_total",
    "Webhook deliveries that finished, by result (delivered, dead_lettered, gone, "
    "cancelled).",
    label_names=("result",),
)
_emitted_total = _tel_metrics.CounterVec(
    "hyperdjango_webhook_emitted_total",
    "Deliveries emit() wrote (new) or found already written for the same "
    "event id (duplicate).",
    label_names=("result",),
)
_attempt_seconds = _tel_metrics.Histogram(
    "hyperdjango_webhook_attempt_duration_seconds",
    "Wall time of one webhook attempt, from name resolution to the response head.",
)
_OUTCOME_LABELS: frozendict[AttemptOutcome, tuple[str]] = frozendict(
    {o: (o.value,) for o in AttemptOutcome}
)
_RESULT_LABELS: frozendict[DeliveryState, tuple[str]] = frozendict(
    {s: (s.value,) for s in FINISHED_STATES}
)
_NEW = ("new",)
_DUPLICATE = ("duplicate",)


# ── Target policy and resolution ────────────────────────────────────────────

type Resolver = Callable[[str, int], Awaitable[Sequence[str]]]
"""Resolve ``(host, port)`` to the addresses a connection could reach."""


async def system_resolver(host: str, port: int) -> tuple[str, ...]:
    """The host's resolver, through the running loop (no blocking call)."""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(
        host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
    )
    return tuple(dict.fromkeys(str(info[4][0]) for info in infos))


type _Network = ipaddress.IPv4Network | ipaddress.IPv6Network


@dataclass(frozen=True, slots=True)
class TargetPolicy:
    """What a webhook target may be. Production is the default: https only,
    public addresses only."""

    allow_http: bool = False
    allowed_networks: tuple[_Network, ...] = ()
    #: The ports a target may name; empty lets any port through.
    allowed_ports: tuple[int, ...] = ()

    @classmethod
    def from_settings(cls) -> TargetPolicy:
        """The policy for webhook targets, from the ``WEBHOOK_*`` settings."""
        named = cls.from_named_settings(
            allow_http="WEBHOOK_ALLOW_HTTP",
            allowed_private_networks="WEBHOOK_ALLOWED_PRIVATE_NETWORKS",
        )
        return cls(
            allow_http=named.allow_http,
            allowed_networks=named.allowed_networks,
            allowed_ports=tuple(int(p) for p in get_setting("WEBHOOK_ALLOWED_PORTS")),
        )

    @classmethod
    def from_named_settings(
        cls, *, allow_http: str, allowed_private_networks: str
    ) -> TargetPolicy:
        """The policy one outbound caller's own pair of settings states.

        Production is the default — https, public addresses — and the two
        named settings are the development openings: plain http, and the
        CIDRs of non-public addresses a target may be on (a peer router or a
        local model server on loopback). Every caller of
        :func:`hyperdjango.outbound.request` that is pointed at a URL an
        operator configures names its own pair (the marketplace gateway's,
        federation's, the embeddings client's), so opening one never opens
        another.
        """
        return cls(
            allow_http=bool(get_setting(allow_http)),
            allowed_networks=tuple(
                ipaddress.ip_network(n) for n in get_setting(allowed_private_networks)
            ),
        )

    def refusal(self, address: str) -> str | None:
        """Why a connection to ``address`` is refused, or None."""
        if address in _METADATA_ADDRESSES:
            return f"{address} is a cloud metadata address"
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return f"{address!r} is not an IP address"
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            if str(ip.ipv4_mapped) in _METADATA_ADDRESSES:
                return f"{address} is a cloud metadata address"
        if not ip_is_blocked(address):
            return None
        if any(ip in net for net in self.allowed_networks if ip.version == net.version):
            return None
        return f"{address} is not a public address"


@dataclass(frozen=True, slots=True)
class ResolvedTarget:
    """A webhook URL judged sendable, and the addresses it was judged by.

    ``addresses`` are what the send connects to, in order — never the name
    again, so a name that changes its answer after the check cannot move the
    request.
    """

    url: str
    scheme: str
    host: str
    port: int
    host_header: str
    request_target: str
    addresses: tuple[str, ...]


#: One DNS label: letters, digits, hyphens and underscores (service names),
#: 1 to 63 characters, never starting or ending with a hyphen.
_HOST_LABEL = immortal(re.compile(r"(?!-)[A-Za-z0-9_-]{1,63}(?<!-)\Z"))
#: The longest host name DNS carries, without its trailing dot.
_MAX_HOST_LENGTH = 253


def _check_host_name(host: str) -> None:
    """Refuse a host name no resolver can look up: an empty label (``a..com``),
    a label past 63 characters, a name past 253, or a character outside a
    label's alphabet. Checked here so the resolver never sees one (the
    system's raises ``UnicodeError`` encoding it, not ``OSError``)."""
    name = host.removesuffix(".")
    if not name or len(name) > _MAX_HOST_LENGTH:
        raise WebhookTargetRefused(
            f"host {host[:64]!r} is not a host name (1 to {_MAX_HOST_LENGTH} characters)"
        )
    for label in name.split("."):
        if not _HOST_LABEL.match(label):
            raise WebhookTargetRefused(
                f"host {host[:64]!r} has a label {label[:64]!r} that is not a DNS "
                "label (1 to 63 letters, digits, hyphens or underscores)"
            )


def _parse_target(url: str, policy: TargetPolicy) -> ResolvedTarget:
    """Everything about ``url`` that needs no name resolution; ``addresses``
    is empty for a host name and the literal for an IP literal."""
    if not isinstance(url, str):
        raise WebhookTargetRefused(f"a webhook URL is text, not {type(url).__name__}")
    if len(url) > MAX_URL_LENGTH:
        raise WebhookTargetRefused(
            f"the URL is {len(url)} characters; at most {MAX_URL_LENGTH}"
        )
    if not url.isascii() or any(c <= " " or c == "\x7f" for c in url):
        raise WebhookTargetRefused(
            "the URL must be plain ASCII with no spaces or control characters "
            "(write an international host name in its xn-- form)"
        )
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise WebhookTargetRefused(f"the URL does not parse: {exc}") from exc
    scheme = parts.scheme.lower()
    if scheme != "https" and not (scheme == "http" and policy.allow_http):
        raise WebhookTargetRefused(
            f"scheme {parts.scheme!r} is not allowed; a webhook URL is https"
        )
    if parts.username is not None or parts.password is not None:
        raise WebhookTargetRefused("the URL carries credentials; sign with the secret")
    if parts.fragment:
        raise WebhookTargetRefused("the URL has a fragment, which is never sent")
    host = parts.hostname
    if not host:
        raise WebhookTargetRefused("the URL has no host")
    default_port = 443 if scheme == "https" else 80
    if port == 0:
        raise WebhookTargetRefused("port 0 is not a port")
    effective_port = default_port if port is None else port
    if policy.allowed_ports and effective_port not in policy.allowed_ports:
        raise WebhookTargetRefused(
            f"port {effective_port} is not an allowed webhook port "
            f"(WEBHOOK_ALLOWED_PORTS={list(policy.allowed_ports)})"
        )
    literal: tuple[str, ...] = ()
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        literal = (str(ip),)
    else:
        _check_host_name(host)
        candidates = ipv4_literal_candidates(host)
        if candidates:
            # A spelling of an IPv4 address other than dotted decimal
            # (octal, hex, a short or integer form). Parsers disagree on what
            # it means; the one reading this platform connects to would be a
            # guess, so none is.
            raise WebhookTargetRefused(
                f"host {host!r} is an IPv4 address in a non-canonical spelling; "
                "write it as four decimal octets"
            )
    shown_host = f"[{host}]" if ip is not None and ip.version == 6 else host
    host_header = shown_host if port is None else f"{shown_host}:{port}"
    request_target = parts.path or "/"
    if parts.query:
        request_target = f"{request_target}?{parts.query}"
    return ResolvedTarget(
        url=url,
        scheme=scheme,
        host=host,
        port=effective_port,
        host_header=host_header,
        request_target=request_target,
        addresses=literal,
    )


async def resolve_target(
    url: str, *, policy: TargetPolicy | None = None, resolver: Resolver | None = None
) -> ResolvedTarget:
    """``url`` as a target this platform will send to, or a refusal.

    Every address the host resolves to must pass ``policy`` (the settings'
    policy by default): one internal answer among public ones refuses the
    whole name, since a client could be handed either.

    Raises:
        WebhookTargetRefused: The URL or an address it resolves to is refused.
        WebhookTargetUnresolved: The host did not resolve.
    """
    chosen = TargetPolicy.from_settings() if policy is None else policy
    parsed = _parse_target(url, chosen)
    addresses = parsed.addresses
    if not addresses:
        lookup = system_resolver if resolver is None else resolver
        try:
            answered = await lookup(parsed.host, parsed.port)
        except UnicodeError as exc:
            # The name cannot be encoded for a lookup (a label the check above
            # let through that the system's IDNA codec still refuses).
            raise WebhookTargetRefused(
                f"host {parsed.host[:64]!r} cannot be looked up: {exc}"
            ) from exc
        except OSError as exc:
            raise WebhookTargetUnresolved(
                f"host {parsed.host!r} did not resolve: {exc}"
            ) from exc
        addresses = tuple(dict.fromkeys(str(a) for a in answered))
        if not addresses:
            raise WebhookTargetUnresolved(f"host {parsed.host!r} resolved to nothing")
    for address in addresses:
        why = chosen.refusal(address)
        if why is not None:
            raise WebhookTargetRefused(f"host {parsed.host!r} resolves to {why}")
    return ResolvedTarget(
        url=parsed.url,
        scheme=parsed.scheme,
        host=parsed.host,
        port=parsed.port,
        host_header=parsed.host_header,
        request_target=parsed.request_target,
        addresses=addresses,
    )


# ── Signing ─────────────────────────────────────────────────────────────────


def _signed_message(timestamp: int, body: bytes) -> bytes:
    return f"{timestamp}.".encode("ascii") + body


def sign_payload(secret: str, timestamp: int, body: bytes) -> str:
    """The hex HMAC-SHA256 of ``"<timestamp>." + body`` under ``secret``.

    An endpoint's secret is a row, not a process-lifetime value, so its key
    bytes are encoded here per signature rather than pinned with
    ``signing_key`` (a pin is permanent: every rotated-out secret would stay
    in memory for the life of the process).
    """
    return hmac_sha256_hex(secret.encode("utf-8"), _signed_message(timestamp, body))


def signature_header(secrets: Sequence[str], timestamp: int, body: bytes) -> str:
    """The ``Hyper-Signature`` value: ``t=<timestamp>`` and one ``v1`` per secret."""
    signed = ",".join(f"v1={sign_payload(s, timestamp, body)}" for s in secrets)
    return f"t={timestamp},{signed}"


@dataclass(frozen=True, slots=True)
class VerifiedWebhook:
    """A received delivery whose signature and timestamp checked out."""

    event_id: str
    event_type: str
    created_at: str
    data: dict[str, JSONValue]
    timestamp: int


def _parse_signature(header: str) -> tuple[int, tuple[str, ...]]:
    if not isinstance(header, str) or not header:
        raise WebhookSignatureError("missing signature header")
    if len(header) > MAX_SIGNATURE_HEADER_LENGTH:
        raise WebhookSignatureError("signature header too long")
    timestamp: int | None = None
    signatures: list[str] = []
    for part in header.split(",", MAX_SIGNATURES + 1):
        key, sep, value = part.strip().partition("=")
        if not sep:
            raise WebhookSignatureError("malformed signature header")
        if key == "t":
            if timestamp is not None or not value.isascii() or not value.isdigit():
                raise WebhookSignatureError("malformed timestamp")
            if len(value) > 12:
                raise WebhookSignatureError("malformed timestamp")
            timestamp = int(value)
        elif key == "v1":
            if len(signatures) >= MAX_SIGNATURES:
                raise WebhookSignatureError("too many signatures")
            # Exactly what a sender writes: 64 lowercase hex digits. Anything
            # else is refused here, so the constant-time compare only ever
            # sees ASCII of the right length (a non-ASCII value raised a
            # TypeError out of it — a 500, not a refusal).
            if not _V1_SIGNATURE.match(value):
                raise WebhookSignatureError("malformed v1 signature")
            signatures.append(value)
        # Other schemes are ignored: a later sender version may add one.
    if timestamp is None:
        raise WebhookSignatureError("no timestamp in the signature header")
    if not signatures:
        raise WebhookSignatureError("no v1 signature in the signature header")
    return timestamp, tuple(signatures)


@dataclass(slots=True)
class WebhookVerifier:
    """Checks deliveries on the RECEIVING side.

    Build it once, with every secret that should be accepted — the current one
    and, while rotating, the next or previous one::

        verifier = WebhookVerifier(secrets=(settings.HOOK_SECRET,))

        async def receive(request):
            try:
                hook = verifier.verify(request.body, request.headers.get(
                    "hyper-signature", ""))
            except WebhookSignatureError:
                return Response.error(400, "bad signature")
            if already_seen(hook.event_id):     # at least once: deduplicate
                return Response.json({"ok": True})
            ...

    A signature verifies when ANY ``v1`` in the header matches ANY accepted
    secret, compared in constant time, and the timestamp is within
    ``tolerance_seconds`` of this process's clock either way (default
    ``WEBHOOK_SIGNATURE_TOLERANCE_SECONDS``).
    """

    secrets: tuple[str, ...]
    tolerance_seconds: int | None = None
    _keys: tuple[bytes, ...] = ()

    def __post_init__(self) -> None:
        if isinstance(self.secrets, str):
            raise TypeError("secrets= is a tuple of secrets, not one string")
        if not self.secrets or any(not s for s in self.secrets):
            raise ValueError("a WebhookVerifier needs at least one non-empty secret")
        # Pinned: a verifier lives as long as the process that receives.
        self._keys = tuple(signing_key(s) for s in self.secrets)

    def verify(self, body: bytes, header: str) -> VerifiedWebhook:
        """The delivery in ``body``, or :class:`WebhookSignatureError`."""
        timestamp, signatures = _parse_signature(header)
        tolerance = (
            int(get_setting("WEBHOOK_SIGNATURE_TOLERANCE_SECONDS"))
            if self.tolerance_seconds is None
            else self.tolerance_seconds
        )
        now = int(utc_now().timestamp())
        if abs(now - timestamp) > tolerance:
            raise WebhookSignatureError(
                "timestamp outside the tolerance window (a replay, or a clock "
                "that is off)"
            )
        message = _signed_message(timestamp, body)
        matched = False
        for key in self._keys:
            for signature in signatures:
                # Every pair is compared: stopping at the first match would
                # make the time taken depend on which secret matched.
                matched |= hmac_sha256_verify(key, message, signature)
        if not matched:
            raise WebhookSignatureError("no signature matches an accepted secret")
        try:
            envelope = fast_json_loads(body)
        except ValueError as exc:
            raise WebhookSignatureError("the signed body is not JSON") from exc
        if not isinstance(envelope, dict):
            raise WebhookSignatureError("the signed body is not an event envelope")
        event_id = envelope.get("id")
        event_type = envelope.get("type")
        created_at = envelope.get("created_at")
        data = envelope.get("data")
        if (
            not isinstance(event_id, str)
            or not isinstance(event_type, str)
            or not isinstance(created_at, str)
            or not isinstance(data, dict)
        ):
            raise WebhookSignatureError("the signed body is not an event envelope")
        return VerifiedWebhook(
            event_id=event_id,
            event_type=event_type,
            created_at=created_at,
            data=data,
            timestamp=timestamp,
        )


# ── Backoff ─────────────────────────────────────────────────────────────────


def backoff_delay(failed_attempts: int, *, base: float, cap: float) -> float:
    """Seconds to wait after the ``failed_attempts``-th failure.

    The nominal delay is ``base * 2**(failed_attempts - 1)`` capped at ``cap``;
    the delay is drawn from ``[nominal, 1.5 * nominal)`` (0 when the nominal
    is), so every waiting delivery does not come back at once and none comes
    back before the delay the operator configured (:mod:`hyperdjango.backoff`).
    """
    return spread(exponential(failed_attempts, first=base, cap=cap), 0.5)


# ── Transport ───────────────────────────────────────────────────────────────

# Certificate and host-name verification on, the platform's trust store.
_TLS_CONTEXT = ssl.create_default_context()


class MalformedResponse(Exception):
    """The peer's answer is not an HTTP/1.x response this reader accepts."""


@dataclass(frozen=True, slots=True)
class _Reply:
    status: int
    excerpt: str


def _clean_excerpt(raw: bytes) -> str:
    text = raw.decode("utf-8", errors="replace")
    return "".join(c if c.isprintable() or c in "\n\t" else "�" for c in text)


async def _read_line(reader: asyncio.StreamReader) -> bytes:
    try:
        return await reader.readuntil(b"\r\n")
    except asyncio.LimitOverrunError as exc:
        raise MalformedResponse("a response line is too long") from exc
    except asyncio.IncompleteReadError as exc:
        raise MalformedResponse("the connection closed mid-response") from exc


@dataclass(frozen=True, slots=True)
class ResponseHead:
    """A final (non-1xx) HTTP/1.x response's status and body framing: its
    ``Content-Length`` (``None`` when absent) and whether the body is
    chunked (``Transfer-Encoding`` ending in ``chunked`` — which, when both
    are sent, is the framing and the length is ignored, RFC 9112 section
    6.3)."""

    status: int
    content_length: int | None
    chunked: bool


async def read_response_head(reader: asyncio.StreamReader) -> ResponseHead:
    """Read one response's head from ``reader``, past at most
    :data:`_MAX_INTERIM_RESPONSES` interim (1xx) responses, every line bounded
    by the reader's limit and at most :data:`_MAX_HEADER_LINES` header lines
    — the platform's one reader of an HTTP/1 response head
    (:func:`connect_pinned`'s callers). Raises :class:`MalformedResponse`
    naming what is wrong."""
    for _ in range(_MAX_INTERIM_RESPONSES + 1):
        head = await _read_one_head(reader)
        if head.status >= 200:
            return head
    raise MalformedResponse("too many interim (1xx) responses")


async def _read_one_head(reader: asyncio.StreamReader) -> ResponseHead:
    line = await _read_line(reader)
    matched = _STATUS_LINE.match(line)
    if matched is None:
        raise MalformedResponse("the response does not start with an HTTP/1 status")
    status = int(matched.group(1))
    length: int | None = None
    chunked = False
    for _ in range(_MAX_HEADER_LINES):
        header = await _read_line(reader)
        if header == b"\r\n":
            return ResponseHead(status, None if chunked else length, chunked)
        name, sep, value = header.partition(b":")
        if not sep:
            raise MalformedResponse("a response header has no ':'")
        field_name = name.strip().lower()
        if field_name == b"content-length":
            text = value.strip()
            if not ascii_digits(text) or len(text) > 18:
                raise MalformedResponse("the Content-Length is not a number")
            length = int(text)
        elif field_name == b"transfer-encoding":
            codings = value.strip().lower()
            chunked = codings.rsplit(b",", 1)[-1].strip() == b"chunked"
    raise MalformedResponse(f"more than {_MAX_HEADER_LINES} response headers")


async def _exchange(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, request: bytes
) -> _Reply:
    writer.write(request)
    await writer.drain()
    head = await read_response_head(reader)
    length = head.content_length
    wanted = _EXCERPT_BYTES if length is None else min(length, _EXCERPT_BYTES)
    raw = b""
    while len(raw) < wanted:
        chunk = await reader.read(wanted - len(raw))
        if not chunk:
            break
        raw += chunk
    return _Reply(status=head.status, excerpt=_clean_excerpt(raw))


async def _post(
    target: ResolvedTarget, headers: list[tuple[str, str]], body: bytes
) -> tuple[_Reply, str]:
    """POST ``body`` to the first of ``target.addresses`` that accepts a
    connection. Returns the reply and the address it came from."""
    head = [f"POST {target.request_target} HTTP/1.1", f"Host: {target.host_header}"]
    head.extend(f"{name}: {value}" for name, value in with_traceparent(headers))
    head.append(f"Content-Length: {len(body)}")
    head.append("Connection: close")
    request = ("\r\n".join(head) + "\r\n\r\n").encode("ascii") + body
    pinned = await connect_pinned(target, limit=_LINE_LIMIT)
    try:
        return await _exchange(pinned.reader, pinned.writer, request), pinned.address
    finally:
        pinned.writer.close()


@dataclass(frozen=True, slots=True)
class PinnedConnection:
    """A connection to one of the addresses a target was JUDGED by
    (:func:`resolve_target`) — never to its name again — and the address."""

    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    address: str


async def connect_pinned(
    target: ResolvedTarget, *, limit: int = _LINE_LIMIT
) -> PinnedConnection:
    """Open a connection to the first of ``target.addresses`` that accepts
    one — TLS with certificate and host-name verification for ``https``
    (the host name sent as SNI, the judged address dialled) — the platform's
    one SSRF-pinned connect: a webhook delivery and every other outbound
    call to a URL someone else wrote go through it, so a name that changes
    its answer after the check cannot move the connection. ``limit`` bounds
    one line the reader will buffer. Raises the last connect error (an
    ``OSError``, ``ssl.SSLError`` among them) when no address accepts; the
    caller bounds the wait (``asyncio.timeout``)."""
    tls = _TLS_CONTEXT if target.scheme == "https" else None
    last_error: OSError = OSError("the target has no address to connect to")
    for address in target.addresses:
        try:
            reader, writer = await asyncio.open_connection(
                address,
                target.port,
                ssl=tls,
                server_hostname=target.host if tls is not None else None,
                limit=limit,
            )
        except OSError as exc:
            last_error = exc
            continue
        return PinnedConnection(reader, writer, address)
    raise last_error


# ── Installation ────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _Installed:
    # The queue's interface (hyperdjango.queueing): naming JobQueue in a
    # dataclass field would load the job engine whenever this module loads.
    queue: Queue
    resolver: Resolver


_installed: _Installed | None = None


def _config() -> _Installed:
    installed = _installed
    if installed is None:
        raise WebhooksNotInstalled(
            "webhooks are not installed: call install_webhooks(queue) with the "
            "JobQueue whose workers deliver them"
        )
    return installed


def _resolver() -> Resolver:
    installed = _installed
    return system_resolver if installed is None else installed.resolver


def install_webhooks(
    queue: JobQueue, *, resolver: Resolver | None = None
) -> type[AttemptDelivery]:
    """Make :func:`emit` usable, delivering on ``queue``; the delivery job
    class, :class:`~hyperdjango.webhooks_jobs.AttemptDelivery`.

    The application installs the queue's workers (``queue.install(app)``);
    each delivery attempt is one job of the returned class on it (its rows
    carry ``job_name_of(AttemptDelivery)`` as their job class, so a caller can
    find, count or enqueue them with it), and every
    ``WEBHOOK_SWEEP_INTERVAL_SECONDS`` an idle worker runs
    :func:`sweep_stuck`, so a delivery whose worker or job was lost is
    attempted again without a schedule the application has to add.
    ``resolver`` replaces the host's name resolution for every target check
    (a test seam, or a resolver the deployment trusts more).
    """
    global _installed
    # Resolving the job class registers it in this process now, so a worker
    # that claims a pending attempt before any emit here runs it.
    logger.info(
        "webhooks: deliveries are {job} on queue {queue}",
        job=job_name_of(AttemptDelivery),
        queue=queue.name,
    )
    queue.on_idle(
        "hyperdjango.webhooks.sweep_stuck",
        _sweep_on_idle,
        every_seconds=float(get_setting("WEBHOOK_SWEEP_INTERVAL_SECONDS")),
    )
    _installed = _Installed(
        queue=queue, resolver=system_resolver if resolver is None else resolver
    )
    return AttemptDelivery


async def _enqueue_attempt(
    installed: _Installed,
    delivery_id: int,
    attempt: int,
    generation: int,
    *,
    run_in_seconds: float | None = None,
    using: Database | None = None,
) -> None:
    """One attempt job, on the caller's transaction when one is open --
    the one open on ``using``, the handle the delivery row was written
    through, when given (``JobQueue.enqueue``)."""
    await installed.queue.enqueue(
        AttemptDelivery,
        max_attempts=ATTEMPT_JOB_ATTEMPTS,
        retry_delay_seconds=ATTEMPT_JOB_RETRY_DELAY_SECONDS,
        run_in_seconds=run_in_seconds,
        using=using,
        delivery_id=delivery_id,
        attempt=attempt,
        generation=generation,
    )


# ── Endpoints ───────────────────────────────────────────────────────────────


def _checked_owner(owner: EntityRef) -> EntityRef:
    if not isinstance(owner, EntityRef):
        raise TypeError(f"owner is an EntityRef, not {type(owner).__name__}")
    if not _OWNER_TYPE.match(owner.type):
        raise ValueError(
            f"owner type {owner.type[:64]!r}: a lowercase dotted name of at most "
            "64 characters"
        )
    return owner


def _checked_event_types(event_types: Iterable[str]) -> list[str]:
    if isinstance(event_types, str):
        raise TypeError("event_types is a list of names, not one string")
    chosen: dict[str, None] = {}
    for name in event_types:
        if len(chosen) >= MAX_EVENT_TYPES_PER_ENDPOINT:
            raise ValueError(
                f"an endpoint lists at most {MAX_EVENT_TYPES_PER_ENDPOINT} event types"
            )
        if not isinstance(name, str):
            raise TypeError(f"an event type is a name, not {type(name).__name__}")
        chosen[_declared(name).name] = None
    return list(chosen)


def _checked_filters(
    filters: Mapping[str, Sequence[FilterValue]] | None,
) -> dict[str, list[FilterValue]]:
    if filters is None:
        return {}
    if not isinstance(filters, Mapping):
        raise TypeError(
            f"filters map field names to values, not {type(filters).__name__}"
        )
    if len(filters) > MAX_FILTER_KEYS:
        raise ValueError(f"an endpoint filters on at most {MAX_FILTER_KEYS} fields")
    out: dict[str, list[FilterValue]] = {}
    for key, values in filters.items():
        if not isinstance(key, str) or not _FILTER_KEY.match(key):
            raise ValueError(
                f"filter field {str(key)[:64]!r}: a lowercase name of letters, "
                "digits and _ (a top-level field of the event's data)"
            )
        if isinstance(values, str) or not isinstance(values, Sequence):
            raise TypeError(f"filter {key}: a list of accepted values")
        if not 1 <= len(values) <= MAX_FILTER_VALUES:
            raise ValueError(f"filter {key}: 1 to {MAX_FILTER_VALUES} accepted values")
        accepted: list[FilterValue] = []
        for value in values:
            match value:
                case bool():
                    accepted.append(value)
                case int() if _BIGINT_LOW <= value <= _BIGINT_HIGH:
                    accepted.append(value)
                case str() if len(value) <= MAX_FILTER_TEXT:
                    accepted.append(value)
                case _:
                    raise ValueError(
                        f"filter {key}: a value is a string (at most {MAX_FILTER_TEXT} "
                        "characters), a 64-bit integer or true/false — not "
                        f"{value!r}"[:200]
                    )
        out[key] = accepted
    return out


@dataclass(slots=True, init=False)
class EventFields:
    """The top-level fields of an event's ``data`` a filter can match, as
    typed arrays a statement unnests — by the column a filter row holds its
    value in. A field whose value no filter could accept (a nested document,
    a float with a fraction, text past ``MAX_FILTER_TEXT``, an integer past
    64 bits, a name no filter may use) is left out: it matches no filter row,
    exactly as a field the event lacks. Each field carries the number of the
    event it belongs to (1-based), for a batch."""

    text_events: list[int]
    text_fields: list[str]
    text_values: list[str]
    int_events: list[int]
    int_fields: list[str]
    int_values: list[int]
    bool_events: list[int]
    bool_fields: list[str]
    bool_values: list[bool]

    def __init__(self) -> None:
        """Written out: one is built for every emit, and a generated
        constructor reads closure cells."""
        self.text_events = []
        self.text_fields = []
        self.text_values = []
        self.int_events = []
        self.int_fields = []
        self.int_values = []
        self.bool_events = []
        self.bool_fields = []
        self.bool_values = []

    def add(self, n: int, data: dict[str, JSONValue]) -> None:
        """The matchable fields of event ``n``'s ``data``."""
        # bounded: one event's top-level fields, its body capped by
        # WEBHOOK_MAX_PAYLOAD_BYTES before this runs
        for name, value in data.items():
            if not _FILTER_KEY.match(name):
                continue
            match value:
                case bool():
                    self.bool_events.append(n)
                    self.bool_fields.append(name)
                    self.bool_values.append(value)
                case int() if _BIGINT_LOW <= value <= _BIGINT_HIGH:
                    self._integer(n, name, value)
                case float() if value.is_integer() and (
                    _BIGINT_LOW <= value <= _BIGINT_HIGH
                ):
                    # JSON compares 3.0 and 3 equal; so does a filter.
                    self._integer(n, name, int(value))
                case str() if len(value) <= MAX_FILTER_TEXT:
                    self.text_events.append(n)
                    self.text_fields.append(name)
                    self.text_values.append(value)

    def _integer(self, n: int, name: str, value: int) -> None:
        self.int_events.append(n)
        self.int_fields.append(name)
        self.int_values.append(value)

    def params(self) -> EventFieldBinds:
        """The nine array binds, in the order the emit statements take them."""
        return (
            self.text_events,
            self.text_fields,
            self.text_values,
            self.int_events,
            self.int_fields,
            self.int_values,
            self.bool_events,
            self.bool_fields,
            self.bool_values,
        )


def _new_secret() -> str:
    return SECRET_PREFIX + generate_token(32)


@dataclass(frozen=True, slots=True)
class CreatedEndpoint:
    """A new endpoint, what it subscribes to, and its secret — the one time
    the secret is handed out."""

    endpoint: WebhookEndpoint
    secret: str
    subscription: EndpointSubscription


async def _refuse_target(owner: EntityRef, url: str, exc: WebhookTargetRefused) -> None:
    host = urlsplit(url).hostname if isinstance(url, str) and url.isascii() else None
    await arecord_security_event(
        SecurityEvent.WEBHOOK_TARGET_REFUSED,
        detail=f"owner {owner.type}:{owner.int_id} host {str(host)[:128]!r}: "
        f"{str(exc)[:200]}",
    )


async def create_endpoint(
    owner: EntityRef,
    url: str,
    *,
    event_types: Iterable[str] = (),
    filters: Mapping[str, Sequence[FilterValue]] | None = None,
    description: str = "",
    db: Database | None = None,
) -> CreatedEndpoint:
    """Register ``url`` for ``owner``, after checking it is a sendable target.
    ``filters`` narrows the events of its types it receives
    (:class:`WebhookEndpointFilter`).

    Raises:
        WebhookTargetRefused: The URL, or an address its host resolves to, is
            refused (recorded as a security event).
        WebhookEndpointLimitError: The owner has
            ``WEBHOOK_MAX_ENDPOINTS_PER_OWNER`` endpoints already.
        LookupError: An event type is not declared.
    """
    owner = _checked_owner(owner)
    types = _checked_event_types(event_types)
    chosen = _checked_filters(filters)
    if len(description) > MAX_DESCRIPTION_LENGTH:
        raise ValueError(f"description is at most {MAX_DESCRIPTION_LENGTH} characters")
    try:
        await resolve_target(url, resolver=_resolver())
    except WebhookTargetRefused as exc:
        await _refuse_target(owner, url, exc)
        raise
    handle = get_db() if db is None else db
    limit = int(get_setting("WEBHOOK_MAX_ENDPOINTS_PER_OWNER"))
    secret = _new_secret()
    async with handle.transaction():
        await locked_key(handle, "webhooks.owner", owner.type, owner.int_id)
        held = (
            await WebhookEndpoint.objects.using(handle)
            .filter(owner_type=owner.type, owner_id=owner.int_id)
            .count()
        )
        if held >= limit:
            raise WebhookEndpointLimitError(
                f"{owner.type} {owner.int_id} already has {held} webhook endpoints "
                f"(WEBHOOK_MAX_ENDPOINTS_PER_OWNER={limit})"
            )
        endpoint = await WebhookEndpoint(
            owner_type=owner.type,
            owner_id=owner.int_id,
            url=url,
            description=description,
            secret=secret,
        ).save(db=handle)
        await _write_subscription(handle, endpoint.id, types, chosen)
    return CreatedEndpoint(
        endpoint=endpoint,
        secret=secret,
        subscription=EndpointSubscription(
            tuple(types), frozendict({k: tuple(v) for k, v in chosen.items()})
        ),
    )


async def _owned(owner: EntityRef, endpoint_id: int) -> WebhookEndpoint:
    found = await WebhookEndpoint.objects.filter(
        id=endpoint_id, owner_type=owner.type, owner_id=owner.int_id
    ).first()
    if found is None:
        raise WebhookEndpointNotFound(
            f"no webhook endpoint {endpoint_id} belongs to {owner.type} {owner.int_id}"
        )
    return found


async def endpoints_for(owner: EntityRef) -> list[WebhookEndpoint]:
    """``owner``'s endpoints, oldest first (at most the per-owner limit)."""
    owner = _checked_owner(owner)
    return await (
        WebhookEndpoint.objects.filter(owner_type=owner.type, owner_id=owner.int_id)
        .order_by("id")
        .all()
    )


async def rotate_secret(
    owner: EntityRef, endpoint_id: int, *, overlap: timedelta = timedelta(hours=24)
) -> str:
    """Give the endpoint a new secret and return it.

    The old secret keeps signing beside the new one for ``overlap`` (every
    delivery carries both signatures), so the receiver can move to the new
    secret at any point inside it. ``overlap`` zero retires the old secret at
    once.
    """
    owner = _checked_owner(owner)
    if overlap < timedelta(0) or overlap > MAX_ROTATION_OVERLAP:
        raise ValueError(f"overlap is between 0 and {MAX_ROTATION_OVERLAP}")
    secret = _new_secret()
    handle = get_db()
    # Under the owner's lock, reading the endpoint inside the transaction: two
    # rotations at once each keep the secret the other one made current, one
    # after the other, instead of both demoting the same old secret and
    # losing the first rotation's secret (handed to its caller, never signing).
    async with handle.transaction():
        await locked_key(handle, "webhooks.owner", owner.type, owner.int_id)
        endpoint = await _owned(owner, endpoint_id)
        if overlap > timedelta(0):
            endpoint.previous_secret = endpoint.secret
            endpoint.previous_secret_expires_at = utc_now() + overlap
        else:
            endpoint.previous_secret = None
            endpoint.previous_secret_expires_at = None
        endpoint.secret = secret
        await endpoint.save(db=handle)
    return secret


async def set_endpoint_active(owner: EntityRef, endpoint_id: int, active: bool) -> None:
    """Switch an endpoint on or off. Switching it on clears its failure count;
    switching it off cancels its deliveries that have not gone out."""
    owner = _checked_owner(owner)
    endpoint = await _owned(owner, endpoint_id)
    now = utc_now()
    handle = get_db()
    async with handle.transaction():
        if active:
            await _endpoint_writes.filter(id=endpoint.id).update(
                is_active=True,
                disabled_reason="",
                disabled_at=None,
                consecutive_failures=0,
            )
        else:
            await _endpoint_writes.filter(id=endpoint.id).update(
                is_active=False, disabled_reason="owner", disabled_at=now
            )
            await _cancel_unsent(handle, endpoint.id, now)


async def set_endpoint_filters(
    owner: EntityRef,
    endpoint_id: int,
    filters: Mapping[str, Sequence[FilterValue]] | None,
) -> None:
    """Replace what an endpoint's events must hold (None or empty: no
    narrowing). Events emitted from now on are matched against it."""
    owner = _checked_owner(owner)
    chosen = _checked_filters(filters)
    handle = get_db()
    async with handle.transaction():
        # Under the owner's lock, as every endpoint write: two replacements
        # at once leave one of them whole, never their rows interleaved.
        await locked_key(handle, "webhooks.owner", owner.type, owner.int_id)
        endpoint = await _owned(owner, endpoint_id)
        await _write_subscription(handle, endpoint.id, None, chosen)


async def delete_owner_endpoints(
    owner: EntityRef, *, db: Database | None = None
) -> int:
    """Remove every endpoint of ``owner`` (their deliveries and attempts go
    with them), in ``db``'s open transaction when there is one — the owner's
    erasure (an organization's purge). How many went."""
    owner = _checked_owner(owner)
    handle = get_db() if db is None else db
    return await (
        _endpoint_writes.using(handle)
        .filter(owner_type=owner.type, owner_id=owner.int_id)
        .delete()
    )


async def delete_endpoint(owner: EntityRef, endpoint_id: int) -> None:
    """Remove an endpoint, its deliveries and their attempts."""
    owner = _checked_owner(owner)
    endpoint = await _owned(owner, endpoint_id)
    await endpoint.delete()


# ── Emit ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Emitted:
    """What one :func:`emit` wrote."""

    event_id: str
    #: Deliveries written by this call, one per subscribed active endpoint.
    deliveries: tuple[int, ...]
    #: Endpoints that already had a delivery for this event id: nothing new
    #: was written for them.
    duplicates: tuple[int, ...]


#: The event's matchable data fields (``EventFields.params()``, binds $7 to
#: $15) as rows: the event's number, the field, the kind and its value in
#: that kind's column.
_EVENT_FIELDS_CTE = """
fields AS (
    SELECT x.n, x.f AS field_name, 'text' AS kind, x.v AS text_value,
           NULL::bigint AS int_value, NULL::boolean AS bool_value
    FROM unnest($7::bigint[], $8::text[], $9::text[]) AS x(n, f, v)
    UNION ALL
    SELECT x.n, x.f, 'integer', NULL, x.v, NULL
    FROM unnest($10::bigint[], $11::text[], $12::bigint[]) AS x(n, f, v)
    UNION ALL
    SELECT x.n, x.f, 'boolean', NULL, NULL, x.v
    FROM unnest($13::bigint[], $14::text[], $15::boolean[]) AS x(n, f, v)
)"""


def _subscribed(endpoint: str, event_type: str, event_n: str) -> str:
    """The predicate that endpoint ``endpoint`` wants the event numbered
    ``event_n`` of type ``event_type`` (SQL expressions): it lists no type or
    lists this one, and for every field it filters on, the event's field
    holds one of the values it accepts."""
    return f"""(
        NOT EXISTS (SELECT 1 FROM hyper_webhook_endpoint_event_types s
                    WHERE s.endpoint_id = {endpoint}.id)
        OR EXISTS (SELECT 1 FROM hyper_webhook_endpoint_event_types s
                   WHERE s.endpoint_id = {endpoint}.id AND s.event_type = {event_type})
    )
    AND NOT EXISTS (
        SELECT 1 FROM hyper_webhook_endpoint_filters f
        WHERE f.endpoint_id = {endpoint}.id
          AND NOT EXISTS (
              SELECT 1 FROM hyper_webhook_endpoint_filters a
              JOIN fields v ON v.n = {event_n} AND v.field_name = a.field_name
                           AND v.kind = a.kind::text
              WHERE a.endpoint_id = {endpoint}.id AND a.field_name = f.field_name
                AND (a.text_value = v.text_value OR a.int_value = v.int_value
                     OR a.bool_value = v.bool_value)
          )
    )"""


_EMIT_SQL = f"""
WITH {_EVENT_FIELDS_CTE.strip()}, targets AS (
    SELECT w.id FROM hyper_webhook_endpoints w
    WHERE w.owner_type = $1 AND w.owner_id = $2 AND w.is_active
      AND {_subscribed("w", "$3", "1")}
), inserted AS (
    INSERT INTO hyper_webhook_deliveries
        (endpoint_id, event_id, event_type, body, state, attempts, next_attempt_at)
    SELECT id, $4, $3, $5, 'queued', 0, $6 FROM targets
    ON CONFLICT (endpoint_id, event_id) DO NOTHING
    RETURNING id, endpoint_id
)
SELECT t.id AS endpoint_id, i.id AS delivery_id
FROM targets t LEFT JOIN inserted i ON i.endpoint_id = t.id
ORDER BY t.id
"""


def _checked_event_id(event_id: str) -> str:
    if not isinstance(event_id, str) or not _EVENT_ID.match(event_id):
        raise ValueError(
            f"event_id {str(event_id)[:64]!r}: 1 to {MAX_EVENT_ID_LENGTH} "
            "characters of letters, digits and . _ : -"
        )
    return event_id


async def emit(
    owner: EntityRef,
    event_type: str,
    data: dict[str, JSONValue],
    *,
    event_id: str | None = None,
    db: Database | None = None,
) -> Emitted:
    """Deliver an event to each of ``owner``'s active endpoints that wants it.

    Rides the caller's transaction: the deliveries and their tasks become
    visible at COMMIT and vanish on ROLLBACK. ``db`` is the handle that
    transaction is open on — a caller that writes through its own
    :class:`~hyperdjango.database.Database` (a service verb handed ``db=``)
    passes it, so the deliveries join that transaction rather than one on
    the process default; ``None`` is the process default. ``event_id`` is the idempotency
    key (a random one by default): an endpoint that already has a delivery for
    it gets nothing new, whatever ``data`` says this time — the first emit of
    an id is the event.

    Raises:
        WebhooksNotInstalled: :func:`install_webhooks` was not called.
        LookupError: ``event_type`` is not declared.
        ValueError: ``data`` holds a value with no JSON form (NaN, bytes, a
            non-string key), or ``event_id`` is malformed.
        WebhookPayloadTooLarge: The body is larger than
            ``WEBHOOK_MAX_PAYLOAD_BYTES``.
    """
    installed = _config()
    owner = _checked_owner(owner)
    declared = _declared(event_type)
    if not isinstance(data, dict):
        raise TypeError(f"data is a dict, not {type(data).__name__}")
    eid = token_hex(16) if event_id is None else _checked_event_id(event_id)
    now = utc_now()
    body = json_dumps_bind(
        {"id": eid, "type": declared.name, "created_at": now.isoformat(), "data": data}
    )
    limit = int(get_setting("WEBHOOK_MAX_PAYLOAD_BYTES"))
    if len(body) > limit:
        raise WebhookPayloadTooLarge(
            f"the {declared.name} event body is {len(body)} bytes; "
            f"WEBHOOK_MAX_PAYLOAD_BYTES is {limit}"
        )
    handle = get_db() if db is None else db
    fields = EventFields()
    fields.add(1, data)
    written: list[int] = []
    duplicates: list[int] = []
    async with handle.transaction():
        rows = await handle.query(
            _EMIT_SQL,
            owner.type,
            owner.int_id,
            declared.name,
            eid,
            body.decode("utf-8"),
            now,
            *fields.params(),
        )
        for row in rows:
            delivery_id = row["delivery_id"]
            if delivery_id is None:
                duplicates.append(int(row["endpoint_id"]))
                _emitted_total.inc_tuple(_DUPLICATE)
                continue
            written.append(int(delivery_id))
            _emitted_total.inc_tuple(_NEW)
            # Generation 0: a new delivery has not been redelivered.
            await _enqueue_attempt(installed, int(delivery_id), 1, 0, using=handle)
    return Emitted(
        event_id=eid, deliveries=tuple(written), duplicates=tuple(duplicates)
    )


@dataclass(frozen=True, slots=True)
class WebhookEvent:
    """One event of an :func:`emit_many` batch — what :func:`emit` takes as
    arguments."""

    owner: EntityRef
    event_type: str
    data: dict[str, JSONValue]
    event_id: str | None = None


_EMIT_MANY_SQL = f"""
WITH ev AS (
    SELECT * FROM unnest($1::text[], $2::bigint[], $3::text[], $4::text[], $5::text[])
        WITH ORDINALITY AS e(owner_type, owner_id, event_type, event_id, body, n)
), {_EVENT_FIELDS_CTE.strip()}, targets AS (
    SELECT e.n, w.id AS endpoint_id, e.event_type, e.event_id, e.body
    FROM ev e
    JOIN hyper_webhook_endpoints w
      ON w.owner_type = e.owner_type AND w.owner_id = e.owner_id AND w.is_active
     AND {_subscribed("w", "e.event_type", "e.n")}
), inserted AS (
    INSERT INTO hyper_webhook_deliveries
        (endpoint_id, event_id, event_type, body, state, attempts, next_attempt_at)
    SELECT endpoint_id, event_id, event_type, body, 'queued', 0, $6
    FROM targets ORDER BY endpoint_id, event_id
    ON CONFLICT (endpoint_id, event_id) DO NOTHING
    RETURNING id, endpoint_id, event_id
)
SELECT t.n, t.endpoint_id, i.id AS delivery_id
FROM targets t
LEFT JOIN inserted i ON i.endpoint_id = t.endpoint_id AND i.event_id = t.event_id
ORDER BY t.n, t.endpoint_id
"""


async def emit_many(
    events: Sequence[WebhookEvent], *, db: Database | None = None
) -> list[Emitted]:
    """:func:`emit` for many events in ONE statement (and one enqueue of
    their attempts) — each event exactly as :func:`emit` would deliver it:
    to each of its owner's active endpoints that wants its type, idempotent
    by event id (an endpoint that already has a delivery for it gets nothing
    new), riding the caller's transaction. What each wrote, in order.

    Every event is checked (owner, declared type, JSON data, event id,
    size) before anything is written: one refusal writes nothing. Two
    events of one owner with one event id in the batch are one event — the
    first — as two :func:`emit` calls would be.

    Raises what :func:`emit` raises, for the first event that would."""
    installed = _config()
    now = utc_now()
    limit = int(get_setting("WEBHOOK_MAX_PAYLOAD_BYTES"))
    checked: list[tuple[EntityRef, str, str, str]] = []
    datas: list[dict[str, JSONValue]] = []
    for event in events:
        owner = _checked_owner(event.owner)
        declared = _declared(event.event_type)
        if not isinstance(event.data, dict):
            raise TypeError(f"data is a dict, not {type(event.data).__name__}")
        eid = (
            token_hex(16)
            if event.event_id is None
            else _checked_event_id(event.event_id)
        )
        body = json_dumps_bind(
            {
                "id": eid,
                "type": declared.name,
                "created_at": now.isoformat(),
                "data": event.data,
            }
        )
        if len(body) > limit:
            raise WebhookPayloadTooLarge(
                f"the {declared.name} event body is {len(body)} bytes; "
                f"WEBHOOK_MAX_PAYLOAD_BYTES is {limit}"
            )
        checked.append((owner, declared.name, eid, body.decode("utf-8")))
        datas.append(event.data)
    if not checked:
        return []
    # The first event of an (owner, event id) is the event; a later one of
    # the batch is a duplicate of it, whatever its data.
    first: dict[tuple[str, int, str], int] = {}
    sent: list[int] = []
    for n, (owner, _name, eid, _body) in enumerate(checked):
        key = (owner.type, owner.int_id, eid)
        if key not in first:
            first[key] = n
            sent.append(n)
    handle = get_db() if db is None else db
    fields = EventFields()
    # Numbered as the statement's WITH ORDINALITY numbers the events sent.
    for ordinal, n in enumerate(sent, start=1):
        fields.add(ordinal, datas[n])
    written: dict[int, list[int]] = {n: [] for n in range(len(checked))}
    duplicates: dict[int, list[int]] = {n: [] for n in range(len(checked))}
    async with handle.transaction():
        rows = await handle.query(
            _EMIT_MANY_SQL,
            [checked[n][0].type for n in sent],
            [checked[n][0].id for n in sent],
            [checked[n][1] for n in sent],
            [checked[n][2] for n in sent],
            [checked[n][3] for n in sent],
            now,
            *fields.params(),
        )
        for row in rows:
            n = sent[int(row["n"]) - 1]
            endpoint = int(row["endpoint_id"])
            if row["delivery_id"] is None:
                duplicates[n].append(endpoint)
            else:
                written[n].append(int(row["delivery_id"]))
        new = [d for n in sent for d in written[n]]
        if new:
            # Generation 0: a new delivery has not been redelivered.
            await installed.queue.enqueue_many(
                AttemptDelivery,
                [{"delivery_id": d, "attempt": 1, "generation": 0} for d in new],
                max_attempts=ATTEMPT_JOB_ATTEMPTS,
                retry_delay_seconds=ATTEMPT_JOB_RETRY_DELAY_SECONDS,
                using=handle,
            )
    for n, (owner, _name, eid, _body) in enumerate(checked):
        origin = first[(owner.type, owner.int_id, eid)]
        if origin != n:
            # Every endpoint the first reached already has this event id.
            duplicates[n] = [
                int(r["endpoint_id"]) for r in rows if sent[int(r["n"]) - 1] == origin
            ]
    counted_new = sum(len(v) for v in written.values())
    counted_dup = sum(len(v) for v in duplicates.values())
    if counted_new:
        _emitted_total.inc_tuple(_NEW, counted_new)
    if counted_dup:
        _emitted_total.inc_tuple(_DUPLICATE, counted_dup)
    return [
        Emitted(
            event_id=checked[n][2],
            deliveries=tuple(written[n]),
            duplicates=tuple(duplicates[n]),
        )
        for n in range(len(checked))
    ]


# ── Attempts ────────────────────────────────────────────────────────────────

_CLAIMED_COLUMNS = "id, endpoint_id, event_id, event_type, body, attempts, redeliveries"

# Leases are stamped and compared on the DATABASE's clock (now()), never a
# worker's: two hosts whose clocks disagree by more than the lease would
# otherwise both find one lease lapsed and both send the attempt.

# The claim of one named attempt (the task's): the delivery is waiting for
# exactly that attempt of exactly that redelivery generation, or a worker
# making it was lost (its lease lapsed). The generation keeps a task left
# over from before a cancel and redeliver from making the new generation's
# attempt early, before its backoff.
_CLAIM_ATTEMPT_SQL = f"""
UPDATE hyper_webhook_deliveries
SET state = 'sending', lease_token = $3,
    lease_until = now() + make_interval(secs => $4), updated_at = now()
WHERE id = $1 AND attempts = $2 AND redeliveries = $5
  AND (state IN ('queued', 'retrying')
       OR (state = 'sending' AND lease_until < now()))
RETURNING {_CLAIMED_COLUMNS}
"""

# Why a task's claim found nothing: the row as it stands, and how long its
# lease has left on the database clock.
_CLAIM_MISSED_SQL = """
SELECT state, attempts, redeliveries,
       EXTRACT(EPOCH FROM (lease_until - now()))::float8 AS lease_left
FROM hyper_webhook_deliveries WHERE id = $1
"""

# The claim of the next due delivery (run_due's). Due by the platform clock
# ($3, which a test may move); a lapsed lease by the database's.
_CLAIM_DUE_SQL = f"""
UPDATE hyper_webhook_deliveries
SET state = 'sending', lease_token = $1,
    lease_until = now() + make_interval(secs => $2), updated_at = now()
WHERE id = (
    SELECT id FROM hyper_webhook_deliveries
    WHERE (state IN ('queued', 'retrying') AND next_attempt_at <= $3)
       OR (state = 'sending' AND lease_until < now())
    ORDER BY next_attempt_at, id
    LIMIT 1
    FOR UPDATE SKIP LOCKED
)
RETURNING {_CLAIMED_COLUMNS}
"""

# The sweep: a `sending` row whose lease lapsed belonged to a worker that was
# lost; it goes back to `retrying` (the lost attempt is made again, its
# number unchanged) and gets a task.
_SWEEP_LAPSED_SQL = """
UPDATE hyper_webhook_deliveries
SET state = 'retrying', lease_token = '', lease_until = NULL, updated_at = now()
WHERE id IN (
    SELECT id FROM hyper_webhook_deliveries
    WHERE state = 'sending' AND lease_until < now()
    ORDER BY lease_until, id
    LIMIT $1
    FOR UPDATE SKIP LOCKED
)
RETURNING id, attempts, redeliveries
"""

# The sweep: a waiting row more than $3 seconds past its attempt time whose
# task was lost (a task that ran out of its own retries, a queue row removed
# by hand) gets a new one; its attempt time moves to now so the next sweep
# does not queue it again before that task has had its chance.
_SWEEP_OVERDUE_SQL = """
UPDATE hyper_webhook_deliveries
SET next_attempt_at = $2, updated_at = now()
WHERE id IN (
    SELECT id FROM hyper_webhook_deliveries
    WHERE state IN ('queued', 'retrying')
      AND next_attempt_at < $2::timestamptz - make_interval(secs => $3)
    ORDER BY next_attempt_at, id
    LIMIT $1
    FOR UPDATE SKIP LOCKED
)
RETURNING id, attempts, redeliveries
"""

#: The most rows one sweep query recovers; the next sweep takes the rest.
SWEEP_BATCH = 500

_SETTLE_SQL = """
UPDATE hyper_webhook_deliveries
SET state = $3, attempts = attempts + $4, next_attempt_at = $5,
    lease_token = '', lease_until = NULL, last_status = $6, last_error = $7,
    finished_at = $8, updated_at = now()
WHERE id = $1 AND lease_token = $2
"""

_INSERT_ATTEMPT_SQL = """
INSERT INTO hyper_webhook_attempts
    (delivery_id, attempt, outcome, status_code, duration_ms, address, error,
     response_excerpt)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
"""

_ENDPOINT_SUCCESS_SQL = (
    "UPDATE hyper_webhook_endpoints SET consecutive_failures = 0, "
    "last_success_at = $2, updated_at = now() WHERE id = $1"
)
_ENDPOINT_FAILURE_SQL = (
    "UPDATE hyper_webhook_endpoints SET "
    "consecutive_failures = consecutive_failures + 1, last_failure_at = $2, "
    "updated_at = now() WHERE id = $1"
)
_ENDPOINT_DISABLE_SQL = (
    "UPDATE hyper_webhook_endpoints SET is_active = false, "
    "disabled_reason = $3, disabled_at = $2, "
    "consecutive_failures = consecutive_failures + 1, last_failure_at = $2, "
    "updated_at = now() WHERE id = $1"
)
_CANCEL_UNSENT_SQL = (
    "UPDATE hyper_webhook_deliveries SET state = 'cancelled', finished_at = $2, "
    "lease_token = '', lease_until = NULL, updated_at = now() "
    "WHERE endpoint_id = $1 AND state IN ('queued', 'retrying')"
)


async def _cancel_unsent(handle: Database, endpoint_id: int, now: datetime) -> int:
    return await handle.execute(_CANCEL_UNSENT_SQL, endpoint_id, now)


@dataclass(frozen=True, slots=True)
class _Claim:
    delivery_id: int
    endpoint_id: int
    event_id: str
    event_type: str
    body: str
    attempt: int
    #: The delivery's redelivery generation, carried by every task made for it.
    generation: int
    token: str


def _claim_of(row: dict[str, JSONValue], token: str) -> _Claim:
    return _Claim(
        delivery_id=int(row["id"]),
        endpoint_id=int(row["endpoint_id"]),
        event_id=str(row["event_id"]),
        event_type=str(row["event_type"]),
        body=str(row["body"]),
        attempt=int(row["attempts"]) + 1,
        generation=int(row["redeliveries"]),
        token=token,
    )


def delivery_lease_seconds() -> float:
    """How long one claim holds its delivery: the attempt's own bound, plus
    the margin its outcome's writes take."""
    return float(get_setting("WEBHOOK_TIMEOUT_SECONDS")) + _LEASE_MARGIN_SECONDS


@dataclass(frozen=True, slots=True)
class _Result:
    outcome: AttemptOutcome
    status: int | None = None
    address: str = ""
    error: str = ""
    excerpt: str = ""
    duration_ms: int = 0


async def _send(claim: _Claim, endpoint: WebhookEndpoint) -> _Result:
    """Make the attempt: check the target again, sign, POST, classify."""
    timeout = float(get_setting("WEBHOOK_TIMEOUT_SECONDS"))
    started = time.perf_counter()
    body = claim.body.encode("utf-8")
    now = utc_now()
    timestamp = int(now.timestamp())
    headers = [
        ("User-Agent", _USER_AGENT),
        ("Content-Type", "application/json"),
        (EVENT_ID_HEADER, claim.event_id),
        (EVENT_TYPE_HEADER, claim.event_type),
        (ATTEMPT_HEADER, str(claim.attempt)),
        (
            SIGNATURE_HEADER,
            signature_header(endpoint.signing_secrets(now), timestamp, body),
        ),
    ]

    def elapsed_ms() -> int:
        return int((time.perf_counter() - started) * 1000)

    refused: WebhookTargetRefused | None = None
    try:
        async with asyncio.timeout(timeout):
            try:
                target = await resolve_target(endpoint.url, resolver=_resolver())
            except WebhookTargetUnresolved as exc:
                return _Result(
                    AttemptOutcome.TRANSPORT_ERROR,
                    error=str(exc),
                    duration_ms=elapsed_ms(),
                )
            except WebhookTargetRefused as exc:
                refused = exc
            if refused is None:
                reply, address = await _post(target, headers, body)
    except TimeoutError:
        return _Result(
            AttemptOutcome.TIMEOUT,
            error=f"no response within {timeout:g}s",
            duration_ms=elapsed_ms(),
        )
    except (OSError, MalformedResponse) as exc:
        return _Result(
            AttemptOutcome.TRANSPORT_ERROR,
            error=f"{type(exc).__name__}: {exc}",
            duration_ms=elapsed_ms(),
        )
    if refused is not None:
        # Recorded outside the attempt's timeout: a slow security-log write is
        # not a receiver that timed out.
        duration = elapsed_ms()
        await _refuse_target(endpoint.owner, endpoint.url, refused)
        return _Result(AttemptOutcome.REFUSED, error=str(refused), duration_ms=duration)
    if 200 <= reply.status < 300:
        outcome = AttemptOutcome.SUCCESS
    elif reply.status == 410:
        outcome = AttemptOutcome.GONE
    else:
        outcome = AttemptOutcome.HTTP_ERROR
    return _Result(
        outcome,
        status=reply.status,
        address=address,
        error="" if outcome is AttemptOutcome.SUCCESS else f"HTTP {reply.status}",
        excerpt=reply.excerpt,
        duration_ms=elapsed_ms(),
    )


async def _count_dead(handle: Database) -> None:
    count = await handle.query_val(
        "SELECT count(*) FROM hyper_webhook_deliveries WHERE state = 'dead_lettered'"
    )
    # The table's count, read the last time this process dead-lettered
    # or redelivered one.
    deadletters.set_dead_letter_backlog(
        deadletters.DeadLetterSubsystem.WEBHOOKS, count or 0
    )


#: What an attempt outcome that stops the endpoint writes as its reason.
_DISABLING: frozendict[AttemptOutcome, str] = frozendict(
    {
        AttemptOutcome.GONE: "gone",
        AttemptOutcome.REFUSED: "refused",
    }
)


async def _settle(handle: Database, claim: _Claim, result: _Result) -> DeliveryState:
    """Record ``result`` for ``claim`` — fenced on its lease — and schedule
    what follows. Returns the state the delivery is left in."""
    installed = _config()
    now = utc_now()
    max_attempts = int(get_setting("WEBHOOK_MAX_ATTEMPTS"))
    run_in_seconds = 0.0
    if result.outcome is AttemptOutcome.SUCCESS:
        state = DeliveryState.DELIVERED
    elif result.outcome is AttemptOutcome.GONE:
        state = DeliveryState.GONE
    elif result.outcome in _RETRYABLE and claim.attempt < max_attempts:
        state = DeliveryState.RETRYING
        run_in_seconds = backoff_delay(
            claim.attempt,
            base=float(get_setting("WEBHOOK_RETRY_BASE_SECONDS")),
            cap=float(get_setting("WEBHOOK_RETRY_MAX_SECONDS")),
        )
    else:
        state = DeliveryState.DEAD_LETTERED
    finished = state in FINISHED_STATES
    disabled = _DISABLING.get(result.outcome)
    # Counted before the writes: the metric records the attempt even when the
    # outcome cannot be written.
    _attempts_total.inc_tuple(_OUTCOME_LABELS[result.outcome])
    _attempt_seconds.observe(result.duration_ms / 1000.0)
    async with handle.transaction():
        settled = await handle.execute(
            _SETTLE_SQL,
            claim.delivery_id,
            claim.token,
            state.value,
            1,
            now + timedelta(seconds=run_in_seconds),
            result.status,
            result.error[:_MAX_ERROR_LENGTH],
            now if finished else None,
        )
        if settled != 1:
            logger.warning(
                "webhook delivery {delivery} attempt {attempt} ran past its lease; "
                "its outcome ({outcome}) is discarded",
                delivery=claim.delivery_id,
                attempt=claim.attempt,
                outcome=result.outcome.value,
            )
            return DeliveryState.SENDING
        await handle.execute(
            _INSERT_ATTEMPT_SQL,
            claim.delivery_id,
            claim.attempt,
            result.outcome.value,
            result.status,
            result.duration_ms,
            result.address,
            result.error[:_MAX_ERROR_LENGTH],
            result.excerpt[: _EXCERPT_BYTES * 2],
        )
        if result.outcome is AttemptOutcome.SUCCESS:
            await handle.execute(_ENDPOINT_SUCCESS_SQL, claim.endpoint_id, now)
        elif disabled is not None:
            # 410 Gone, or a target this platform no longer sends to: every
            # later event would end the same way, so the endpoint stops and
            # what is waiting for it is cancelled.
            await handle.execute(
                _ENDPOINT_DISABLE_SQL, claim.endpoint_id, now, disabled
            )
            await _cancel_unsent(handle, claim.endpoint_id, now)
        else:
            await handle.execute(_ENDPOINT_FAILURE_SQL, claim.endpoint_id, now)
        if state is DeliveryState.RETRYING:
            await _enqueue_attempt(
                installed,
                claim.delivery_id,
                claim.attempt + 1,
                claim.generation,
                run_in_seconds=run_in_seconds,
                using=handle,
            )
    if finished:
        _deliveries_total.inc_tuple(_RESULT_LABELS[state])
    if state is DeliveryState.DEAD_LETTERED:
        deadletters.count_dead_lettered(deadletters.DeadLetterSubsystem.WEBHOOKS)
        logger.warning(
            "webhook delivery {delivery} ({event}) is a dead letter after "
            "{attempts} attempt(s): {error}",
            delivery=claim.delivery_id,
            event=claim.event_type,
            attempts=claim.attempt,
            error=result.error[:200],
        )
        await _count_dead(handle)
    if disabled is not None:
        await arecord_security_event(
            SecurityEvent.WEBHOOK_ENDPOINT_DISABLED,
            detail=f"endpoint {claim.endpoint_id} was disabled ({disabled}): "
            f"{result.error[:200]}",
        )
    return state


async def _cancel_claim(handle: Database, claim: _Claim) -> DeliveryState:
    now = utc_now()
    settled = await handle.execute(
        _SETTLE_SQL,
        claim.delivery_id,
        claim.token,
        DeliveryState.CANCELLED.value,
        0,
        now,
        None,
        "the endpoint is disabled or gone",
        now,
    )
    if settled == 1:
        _deliveries_total.inc_tuple(_RESULT_LABELS[DeliveryState.CANCELLED])
        return DeliveryState.CANCELLED
    return DeliveryState.SENDING


async def _run(handle: Database, claim: _Claim) -> DeliveryState:
    """Make the claimed attempt and record it. Whatever happens after the
    claim ends in a recorded outcome: a failure of this platform's own (the
    endpoint row does not read — its secret no longer decrypts —, a bug in
    the send) is an ``error`` attempt, retried and then dead-lettered, never
    a delivery left ``sending`` behind a live lease."""
    try:
        endpoint = await WebhookEndpoint.objects.filter(id=claim.endpoint_id).first()
        if endpoint is None or not endpoint.is_active:
            return await _cancel_claim(handle, claim)
        result = await _send(claim, endpoint)
    # blind-except: every failure between the claim and the send's result is this platform's; it is recorded as the attempt's outcome (logged with its traceback) so the delivery retries and dead-letters instead of staying claimed.
    except Exception as exc:
        logger.opt(exception=exc).error(
            "webhook delivery {delivery} attempt {attempt} failed before an "
            "outcome: {kind}: {error}",
            delivery=claim.delivery_id,
            attempt=claim.attempt,
            kind=type(exc).__name__,
            error=str(exc)[:200],
        )
        result = _Result(
            AttemptOutcome.ERROR, error=f"{type(exc).__name__}: {str(exc)[:300]}"
        )
    return await _settle(handle, claim, result)


#: Seconds past a live lease's end at which a deferred task tries again.
_DEFER_MARGIN_SECONDS = 1.0


async def attempt_delivery(
    delivery_id: int, attempt: int, generation: int
) -> dict[str, JSONValue]:
    """The delivery task: make attempt number ``attempt`` of ``delivery_id``'s
    redelivery ``generation``.

    Does nothing when the delivery is no longer waiting for that attempt (a
    sweep made it, an operator cancelled or redelivered it, or it finished).
    When another claim holds the attempt under a live lease — a worker making
    it now, or one that failed after claiming and will not come back — the
    task is not done: it queues itself again for the moment that lease ends
    (``state: deferred``), so a claim that is never settled is taken back
    rather than forgotten. Registered on the queue by :func:`install_webhooks`.
    """
    handle = get_db()
    token = token_hex(16)
    row = await handle.query_one(
        _CLAIM_ATTEMPT_SQL,
        delivery_id,
        attempt - 1,
        token,
        delivery_lease_seconds(),
        generation,
    )
    if row is not None:
        state = await _run(handle, _claim_of(row, token))
        return {"delivery_id": delivery_id, "attempt": attempt, "state": state.value}
    held = await handle.query_one(_CLAIM_MISSED_SQL, delivery_id)
    if (
        held is not None
        and held["state"] == DeliveryState.SENDING.value
        and int(held["attempts"]) == attempt - 1
        and int(held["redeliveries"]) == generation
        and held["lease_left"] is not None
    ):
        wait = max(float(held["lease_left"]), 0.0) + _DEFER_MARGIN_SECONDS
        await _enqueue_attempt(
            _config(), delivery_id, attempt, generation, run_in_seconds=wait
        )
        return {"delivery_id": delivery_id, "attempt": attempt, "state": "deferred"}
    return {"delivery_id": delivery_id, "attempt": attempt, "state": "skipped"}


async def run_due(limit: int = 100) -> int:
    """Attempt every delivery due by the platform clock, up to ``limit``.

    The queue's tasks make each attempt when it falls due, and
    :func:`sweep_stuck` (run by the queue's idle workers) recovers the ones
    whose worker or task was lost; this is for an operator draining a
    backlog now, and tests that move the clock. Returns how many attempts it
    made.
    """
    _config()
    handle = get_db()
    made = 0
    while made < limit:
        token = token_hex(16)
        row = await handle.query_one(
            _CLAIM_DUE_SQL, token, delivery_lease_seconds(), utc_now()
        )
        if row is None:
            break
        await _run(handle, _claim_of(row, token))
        made += 1
    return made


@dataclass(frozen=True, slots=True)
class SweepResult:
    """What one :func:`sweep_stuck` recovered."""

    #: ``sending`` deliveries whose lease lapsed: put back to ``retrying``,
    #: each with a new task (their lost attempt is made again).
    lapsed: int
    #: Waiting deliveries long past their attempt time: each given a new task.
    overdue: int


async def sweep_stuck(*, limit: int = SWEEP_BATCH) -> SweepResult:
    """Recover every delivery nothing will attempt on its own.

    A ``sending`` row whose lease lapsed on the database clock was claimed by
    a worker that was lost (or failed before it could record anything): it
    goes back to ``retrying`` and gets a task. A ``queued``/``retrying`` row
    more than a lease and a sweep interval past its attempt time lost its
    task: it gets a new one. Each row and its task are written in one
    transaction; a delivery that also still has its old task is attempted
    once (the claim is fenced on the attempt number and generation).

    :func:`install_webhooks` makes the queue's idle workers run this every
    ``WEBHOOK_SWEEP_INTERVAL_SECONDS``; it is public for an operator and for
    tests.
    """
    installed = _config()
    handle = get_db()
    grace = delivery_lease_seconds() + float(
        get_setting("WEBHOOK_SWEEP_INTERVAL_SECONDS")
    )
    async with handle.transaction():
        lapsed = await handle.query(_SWEEP_LAPSED_SQL, limit)
        overdue = await handle.query(_SWEEP_OVERDUE_SQL, limit, utc_now(), grace)
        for row in (*lapsed, *overdue):
            await _enqueue_attempt(
                installed,
                int(row["id"]),
                int(row["attempts"]) + 1,
                int(row["redeliveries"]),
                using=handle,
            )
    if lapsed or overdue:
        logger.warning(
            "webhook sweep recovered {lapsed} lapsed and {overdue} overdue deliveries",
            lapsed=len(lapsed),
            overdue=len(overdue),
        )
    return SweepResult(lapsed=len(lapsed), overdue=len(overdue))


async def _sweep_on_idle() -> None:
    """The sweep as the queue's idle job (which needs no result)."""
    await sweep_stuck()


# ── Operator verbs and reads ────────────────────────────────────────────────


_REDELIVER_SQL = (
    "UPDATE hyper_webhook_deliveries d SET state = 'queued', "
    "attempts = 0, next_attempt_at = $2, finished_at = NULL, "
    "last_error = '', last_status = NULL, "
    "redeliveries = d.redeliveries + 1, updated_at = now() "
    "FROM hyper_webhook_endpoints e "
    "WHERE d.id = $1 AND e.id = d.endpoint_id AND e.is_active "
    "AND d.state = ANY($3) "
    "AND ($4::text IS NULL OR (e.owner_type = $4 AND e.owner_id = $5)) "
    "RETURNING d.redeliveries"
)


async def redeliver(delivery_id: int, *, owner: EntityRef | None = None) -> bool:
    """Put a finished delivery back in the outbox, from its first attempt.

    Any finished delivery -- delivered, dead-lettered, gone or cancelled:
    sending a delivered event again is how a receiver that lost it gets it
    back (``hyper webhooks redeliver``); :class:`WebhookDeadLetters` is the
    dead letters' own verb. ``owner`` scopes the verb to that owner's
    endpoints; None is the operator's unscoped form. The delivery is sent
    again only while its endpoint is active. True when it was put back. The
    redelivery is a new generation: a task left over from before (a retry
    queued before a cancel) no longer matches it and does nothing.
    """
    return await _put_back(delivery_id, owner, FINISHED_STATES, get_db())


#: Why a dead letter whose endpoint was disabled is not sent again.
_ENDPOINT_OFF = "its endpoint is not active"


@dataclass(frozen=True, slots=True)
class WebhookDeadLetters:
    """Webhooks' dead letters on ``db`` (``deadletters.DeadLetters``): the
    dead-lettered deliveries -- ``owner``'s endpoints', or every owner's
    (None, the operator's unscoped form) -- of an ``event_type`` (``of``),
    newest first. A retry sends each again from its first attempt (a new
    redelivery generation) while its endpoint is active; another owner's
    delivery reads as not there."""

    FILTER: ClassVar[str] = "event_type"
    ORDER: ClassVar[ListOrder] = ListOrder.NEWEST_FIRST
    NOUN: ClassVar[str] = "delivery"
    SUBSYSTEM: ClassVar[deadletters.DeadLetterSubsystem] = (
        deadletters.DeadLetterSubsystem.WEBHOOKS
    )

    db: Database
    owner: EntityRef | None = None

    async def _visible(self) -> QuerySet:
        """The deliveries ``owner`` may see (every one when None)."""
        deliveries = WebhookDelivery.objects.using(self.db)
        if self.owner is None:
            return deliveries
        owner = _checked_owner(self.owner)
        ids = await (
            WebhookEndpoint.objects.using(self.db)
            .filter(owner_type=owner.type, owner_id=owner.int_id)
            .values_list("id", flat=True)
            .all()
        )
        return deliveries.filter(endpoint_id__in=list(ids))

    async def list(
        self, *, of: str | None = None, limit: int = 100
    ) -> Sequence[WebhookDelivery]:
        chosen = (await self._visible()).filter(state=DeliveryState.DEAD_LETTERED.value)
        if of is not None:
            chosen = chosen.filter(event_type=of)
        return await chosen.order_by("-finished_at", "-id").limit(limit).all()

    async def retry(
        self,
        ids: Sequence[int] | None,
        *,
        of: str | None = None,
        actor: Actor,
        dry_run: bool = False,
    ) -> RetryOutcome[int]:
        asked = None if ids is None else sorted(set(ids))
        visible = await self._visible()
        chosen = visible.filter(state=DeliveryState.DEAD_LETTERED.value)
        if asked is not None:
            chosen = chosen.filter(id__in=asked)
        if of is not None:
            chosen = chosen.filter(event_type=of)
        dead = await chosen.order_by("id").limit(MAX_BATCH).all()
        active = set(
            await WebhookEndpoint.objects.using(self.db)
            .filter(id__in=sorted({d.endpoint_id for d in dead}), is_active=True)
            .values_list("id", flat=True)
            .all()
        )
        unsendable = {d.id: _ENDPOINT_OFF for d in dead if d.endpoint_id not in active}
        sendable = [d.id for d in dead if d.endpoint_id in active]
        taken: list[int] = []
        if dry_run:
            taken = sendable
        else:
            for delivery_id in sendable:
                if await _put_back(
                    delivery_id,
                    self.owner,
                    frozenset({DeliveryState.DEAD_LETTERED}),
                    self.db,
                ):
                    taken.append(delivery_id)
            if taken:
                logger.info(
                    "webhooks: deliveries {ids} sent again by actor {actor} ({via})",
                    ids=taken,
                    actor=actor.id,
                    via=actor.via,
                )
        states = (
            {
                int(row["id"]): DeliveryState(row["state"]).value
                for row in await visible.filter(id__in=asked)
                .values("id", "state")
                .all()
            }
            if asked
            else {}
        )
        if not dry_run:
            await deadletters.count_requeued(self.SUBSYSTEM, len(taken), self.db)
        return outcome_of(
            asked,
            taken,
            states,
            noun=self.NOUN,
            dry_run=dry_run,
            unsendable=unsendable,
        )

    def describe(self, row: WebhookDelivery) -> dict[str, JSONValue]:
        return {
            "id": row.id,
            "endpoint_id": row.endpoint_id,
            "event_type": row.event_type,
            "event_id": row.event_id,
            "attempts": row.attempts,
            "last_status": row.last_status,
            "settled_at": None
            if row.finished_at is None
            else format_datetime(row.finished_at),
            "last_error": row.last_error,
        }


async def _put_back(
    delivery_id: int,
    owner: EntityRef | None,
    states: frozenset[DeliveryState],
    handle: Database,
) -> bool:
    installed = _config()
    now = utc_now()
    allowed = [s.value for s in states]
    if owner is not None:
        owner = _checked_owner(owner)
    async with handle.transaction():
        generation = await handle.query_val(
            _REDELIVER_SQL,
            delivery_id,
            now,
            allowed,
            None if owner is None else owner.type,
            None if owner is None else owner.int_id,
        )
        if generation is None:
            return False
        await _enqueue_attempt(installed, delivery_id, 1, int(generation), using=handle)
    await _count_dead(handle)
    return True


async def deliveries_for(
    owner: EntityRef, endpoint_id: int, *, limit: int = 100
) -> list[WebhookDelivery]:
    """One of ``owner``'s endpoints' deliveries, newest first."""
    owner = _checked_owner(owner)
    endpoint = await _owned(owner, endpoint_id)
    bounded = max(1, min(int(limit), 1000))
    return await (
        WebhookDelivery.objects.filter(endpoint_id=endpoint.id)
        .order_by("-id")
        .limit(bounded)
        .all()
    )


async def attempts_for(
    delivery_id: int, *, owner: EntityRef | None
) -> list[WebhookAttempt]:
    """Every recorded attempt at one delivery, in order.

    ``owner`` scopes the read to that owner's endpoints — another owner's
    delivery reads as no attempts, the same answer as an unknown id; None is
    the operator's unscoped form, stated at the call rather than defaulted.
    """
    if owner is not None:
        owner = _checked_owner(owner)
        found = await WebhookDelivery.objects.filter(id=delivery_id).first()
        if (
            found is None
            or not await WebhookEndpoint.objects.filter(
                id=found.endpoint_id, owner_type=owner.type, owner_id=owner.int_id
            ).exists()
        ):
            return []
    return await (
        WebhookAttempt.objects.filter(delivery_id=delivery_id)
        .order_by("attempt", "id")
        .all()
    )


pin_class(WebhookEventType)
pin_class(TargetPolicy)
pin_class(ResolvedTarget)
pin_class(PinnedConnection)
pin_class(ResponseHead)
pin_class(VerifiedWebhook)
pin_class(Emitted)
pin_class(WebhookDeadLetters)
