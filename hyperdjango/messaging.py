"""Messaging: direct messages to a person through a channel they registered.

A page has to reach a person — by email, by text message, by a phone call,
by a push to their device — and every one of those is a provider that may be
down, slow, or answer twice. The pieces, once:

* :class:`ContactMethod` (``hyper_contact_methods``) — one address a person
  can be reached at on one channel (``email``, ``sms``, …), with its
  verification: a message is sent to it carrying a short code, and the
  address counts as the person's once they type it back
  (:func:`start_verification`, :func:`confirm_verification`). The code is
  never stored, only its HMAC under the deployment's secret.
* a registry of channel adapters (:func:`register_channel`): an adapter has a
  ``name``, declares what it can do (``capabilities``: send, delivery
  receipts, inbound replies, verification codes, rich actions), the settings
  it reads (``settings``: :class:`ChannelSetting`, which ``hyper doctor``
  checks) and the addresses it takes (``address_grammar``), normalises or
  refuses an address (``checked_address``), and sends one
  :class:`MessageRequest`, answering a :class:`MessageOutcome` — SENT (with the
  provider's id), RETRY (try again later) or PERMANENT (never will). A
  distribution ships one as a PLUGIN: a module named by a
  ``hyperdjango.channels`` entry point, imported on the first lookup, that
  calls :func:`register_channel`. Shipped: :class:`EmailChannel` (the platform
  mail backend) and no external provider;
  ``hyperdjango.testkit.fake_channel`` is a fault-injecting provider for tests.
* :class:`MessageDelivery` (``hyper_message_deliveries``) — one message to one
  address, unique by its ``idempotency_key``: sending the same key twice is
  one delivery. ``queued → sending → sent → delivered``, or ``dead`` with its
  reason; a receipt can also say ``failed``. :class:`MessageAttempt` rows are
  its attempts, appended and never changed.

:func:`send_message` writes the delivery AND enqueues its send — one
idempotent job (:class:`~hyperdjango.messaging_jobs.DeliverMessage`) on the
queue given to :func:`install_messaging` — in the caller's transaction: the message goes if and only if the transaction that
caused it commits, and never on the request. The task sends OUTSIDE any
transaction, bounded by ``timeout_seconds``; it records the attempt; on RETRY — or
on any failure of its own, a database error before or after the provider
call — it raises so the queue retries after its backoff, and once
``max_attempts`` are spent, or on PERMANENT, the delivery is ``dead`` with
the reason: no message is ever left queued or sending for good. A worker lost
mid-send is retaken by the queue (the task is idempotent) and sends again —
at least once per delivery; the adapter is given the idempotency key so the
provider can drop the duplicate. :func:`record_receipt` takes a provider's
later "delivered"/"failed".

:func:`install_messaging` names the queue the sends run on, once per process.
"""

import asyncio
import hmac
import math
import re
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, ClassVar, Protocol, runtime_checkable

from hyperdjango import deadletters
from hyperdjango.audit import Actor
from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.conf import (
    SETTING_DEFINITIONS,
    SettingDefinition,
    get_setting,
    register_setting,
)
from hyperdjango.constraints import Check
from hyperdjango.database import Database, get_db
from hyperdjango.deadletters import (
    MAX_BATCH,
    ListOrder,
    RetryOutcome,
    outcome_of,
    states_of,
)
from hyperdjango.emailaddr import is_valid_email
from hyperdjango.entrypoints import EntryPointFailure, discover_entry_points
from hyperdjango.enums import Enum
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import F, Q
from hyperdjango.extensions import Registry
from hyperdjango.fields import EncryptedField, create_field
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.logging import logger
from hyperdjango.mail import EmailMessage
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Index, Model
from hyperdjango.native._crypto import hmac_sha256_hex, signing_key, token_bytes
from hyperdjango.query import QuerySet
from hyperdjango.queueing import Queue
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.retention import Retention
from hyperdjango.security import SecurityEvent, arecord_security_event
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.tenancy import TenantKind, get_tenant
from hyperdjango.timedeltas import DeltaStyle, delta_seconds, naturaldelta
from hyperdjango.types import JSONValue
from hyperdjango.validation.core.coercion import format_datetime
lazy from hyperdjango.jobs.queue import JobQueue, job_name_of
lazy from hyperdjango.messaging_jobs import DeliverMessage

if TYPE_CHECKING:
    from hyperdjango.app import HyperApp
from hyperdjango.write_authority import authority_objects

__all__ = [
    "AttemptOutcome",
    "ChannelAdapter",
    "ChannelCapability",
    "ChannelSetting",
    "InboundChannelAdapter",
    "InboundMessage",
    "InboundRefused",
    "InboundReply",
    "DeliveryReceipt",
    "ReceiptChannelAdapter",
    "RECEIPT_PREFIX",
    "MessageDeadLetters",
    "mount_receipt_routes",
    "mount_inbound_routes",
    "on_inbound",
    "receive_inbound",
    "ContactMethod",
    "ContactRefused",
    "DeliveryState",
    "EMAIL_CHANNEL",
    "EmailChannel",
    "MessageAttempt",
    "MessageDelivery",
    "MessageOutcome",
    "MessageRequest",
    "MessagingNotInstalled",
    "OutcomeKind",
    "VerificationThrottled",
    "add_contact",
    "channel_discovery_failures",
    "channel_names",
    "installed_channels",
    "confirm_verification",
    "install_messaging",
    "messaging_installed",
    "record_receipt",
    "register_channel",
    "send_message",
    "start_verification",
    "StuckDeliveries",
    "stuck_deliveries",
    "unregister_channel",
]

_THIS = sys.modules[__name__]

CHANNEL_MAX = 32
ADDRESS_MAX = 320
LABEL_MAX = 64
PURPOSE_MAX = 64
KEY_MAX = 128
SUBJECT_MAX = 255
#: The channel name of email (:class:`EmailChannel`): what an email contact
#: method's ``channel`` holds.
EMAIL_CHANNEL = "email"
BODY_MAX = 8000
DETAIL_MAX = 2000
PROVIDER_ID_MAX = 255
PROVIDER_MAX = 32
CODE_DIGITS = 6
CODE_TTL = timedelta(minutes=10)
CODE_MAX_TRIES = 5
CODE_SENDS_PER_WINDOW = 5
CODE_SEND_WINDOW = timedelta(hours=1)
KEEP_SETTLED = timedelta(days=30)
#: Contact methods one person may hold. Each can be sent verification codes
#: (``CODE_SENDS_PER_WINDOW`` per address), so the bound on a person's
#: addresses is the bound on the codes one person can have sent to others.
CONTACTS_PER_USER_MAX = 20


class DeliveryState(Enum):
    QUEUED = deadletters.QUEUED
    SENDING = "sending"
    SENT = "sent"
    """The provider accepted it."""
    DELIVERED = "delivered"
    """The provider says it reached the device or mailbox."""
    FAILED = "failed"
    """The provider accepted it, then said it never arrived."""
    DEAD_LETTERED = deadletters.DEAD_LETTERED
    """It will not be sent: refused for good, or its attempts are spent."""


class OutcomeKind(Enum):
    SENT = "sent"
    RETRY = "retry"
    PERMANENT = "permanent"


class AttemptOutcome(Enum):
    SENT = "sent"
    RETRY = "retry"
    PERMANENT = "permanent"
    TIMEOUT = "timeout"
    ERROR = "error"
    """The adapter raised — counted as a retry."""


class ContactMethod(TimestampMixin, Model):
    """One address a person can be reached at on one channel."""

    class Meta:
        table = "hyper_contact_methods"
        write_authority = "hyperdjango.messaging"
        unique_together = [("user_id", "channel", "address")]

    id: int = Field(primary_key=True, auto=True)
    user_id: int = Field(foreign_key=User, on_delete="CASCADE", index=True)
    channel: str = Field(min_length=1, max_length=CHANNEL_MAX)
    address: str = Field(min_length=1, max_length=ADDRESS_MAX)
    label: str = Field(default="", max_length=LABEL_MAX)
    verified_at: datetime | None = Field(default=None)
    code_hash: str = Field(default="", max_length=64, exclude=True)
    code_expires_at: datetime | None = Field(default=None)
    code_tries: int = Field(default=0, ge=0)
    code_sends: int = Field(default=0, ge=0)

    @property
    def verified(self) -> bool:
        return self.verified_at is not None


class MessageDelivery(TimestampMixin, Model):
    """One message to one address."""

    class Meta:
        table = "hyper_message_deliveries"
        write_authority = ("hyperdjango.messaging", "hyperdjango.retention")
        indexes = [
            Index(fields=("provider_message_id",), name="idx_hyper_msg_provider"),
            # A tenant's deliveries, by kind AND id.
            Index(
                fields=("tenant_kind", "tenant_id"),
                name="idx_hyper_msg_tenant",
                where="tenant_id IS NOT NULL",
            ),
        ]
        constraints = [
            # A tenant is a kind AND an id or neither (TenantColumns).
            Check(
                "hyper_message_deliveries_tenant_pair",
                Q(tenant_kind__isnull=True, tenant_id__isnull=True)
                | Q(tenant_kind__isnull=False, tenant_id__isnull=False),
            ),
        ]
        retention = Retention(
            keep=KEEP_SETTLED,
            field="updated_at",
            where=Q(
                state__in=[
                    DeliveryState.DELIVERED.value,
                    DeliveryState.FAILED.value,
                    DeliveryState.DEAD_LETTERED.value,
                    DeliveryState.SENT.value,
                ]
            ),
        )

    id: int = Field(primary_key=True, auto=True)
    idempotency_key: str = Field(min_length=1, max_length=KEY_MAX, unique=True)
    purpose: str = Field(min_length=1, max_length=PURPOSE_MAX)
    contact_method_id: int | None = Field(
        default=None, foreign_key=ContactMethod, on_delete="SET NULL", index=True
    )
    user_id: int | None = Field(
        default=None, foreign_key=User, on_delete="SET NULL", index=True
    )
    channel: str = Field(min_length=1, max_length=CHANNEL_MAX)
    address: str = Field(min_length=1, max_length=ADDRESS_MAX)
    subject: str = Field(default="", max_length=SUBJECT_MAX)
    body: str = create_field(EncryptedField(), exclude=True)
    """Encrypted at rest (a verification code, a page's one-time links are
    in it) and cleared once the provider has the message (sent). A dead
    letter keeps it, so an operator can retry it (``MessageDeadLetters``,
    ``hyper messaging dead-letters retry``); retention deletes the row
    after ``KEEP_SETTLED``."""
    state: DeliveryState = Field(default=DeliveryState.QUEUED)
    attempts: int = Field(default=0, ge=0)
    provider_message_id: str = Field(default="", max_length=PROVIDER_ID_MAX)
    #: The provider that sent it (its channel's, by name): whose id
    #: ``provider_message_id`` is.
    provider: str = Field(default="", max_length=PROVIDER_MAX)
    last_error: str = Field(default="", max_length=DETAIL_MAX)
    sent_at: datetime | None = Field(default=None)
    settled_at: datetime | None = Field(default=None)
    tenant_kind: TenantKind | None = Field(default=None)
    """WHAT the id of the tenant the message was sent in names; NULL for a
    message sent in no tenant, exactly when tenant_id is."""
    tenant_id: int | None = Field(default=None, db_type="BIGINT")
    """The tenant the message was sent in, in the id space tenant_kind names:
    an organization's id and a plain tenant's are different id spaces."""


class InboundReceipt(TimestampMixin, Model):
    """One inbound message a handler acted on, by its provider's id: written
    in the handler's transaction, so a provider retry or a replayed signed
    callback finds it and acts no second time (a reply that does not thread
    answers the contact's NEWEST message, so acting again later could act on
    a different page)."""

    class Meta:
        table = "hyper_message_inbound"
        write_authority = ("hyperdjango.messaging", "hyperdjango.retention")
        unique_together = [("channel", "provider", "provider_message_id")]
        retention = Retention(keep=KEEP_SETTLED, field="created_at")

    id: int = Field(primary_key=True, auto=True)
    channel: str = Field(min_length=1, max_length=CHANNEL_MAX)
    provider: str = Field(min_length=1, max_length=PROVIDER_MAX)
    provider_message_id: str = Field(min_length=1, max_length=PROVIDER_ID_MAX)
    result: str = Field(default="", max_length=PURPOSE_MAX)


class MessageAttempt(TimestampMixin, Model):
    """One provider's try at one attempt of one delivery: attempt ``n`` tries
    the channel's providers in order until one sends it, a row each."""

    class Meta:
        table = "hyper_message_attempts"
        write_authority = "hyperdjango.messaging"
        unique_together = [("delivery_id", "n", "provider")]

    id: int = Field(primary_key=True, auto=True)
    delivery_id: int = Field(foreign_key=MessageDelivery, on_delete="CASCADE")
    n: int = Field(ge=1)
    provider: str = Field(default="", max_length=PROVIDER_MAX)
    outcome: AttemptOutcome = Field()
    detail: str = Field(default="", max_length=DETAIL_MAX)
    duration_ms: int = Field(default=0, ge=0)


# ── Adapters ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class MessageRequest:
    """What an adapter sends: one message, with the key a provider may
    deduplicate on (a lost worker sends it again)."""

    delivery_id: int
    idempotency_key: str
    channel: str
    address: str
    subject: str
    body: str


@dataclass(frozen=True, slots=True)
class MessageOutcome:
    """What a provider answered."""

    kind: OutcomeKind
    provider_message_id: str = ""
    detail: str = ""


class ChannelCapability(Enum):
    """What a channel can do beyond being named."""

    #: Send a message (every channel).
    SEND = "send"
    #: The provider later says delivered or failed (:func:`record_receipt`).
    RECEIPTS = "receipts"
    #: The person can answer — reply, acknowledge — through the channel.
    INBOUND = "inbound"
    #: A short verification code can be carried (:func:`start_verification`).
    VERIFICATION = "verification"


#: A setting name a channel declares: what ``get_setting`` reads, from Django
#: settings or the ``HYPER_<NAME>`` environment variable.
_SETTING_NAME = immortal(re.compile(r"[A-Z][A-Z0-9_]*\Z"))
#: A channel name: what a contact method and a message store.
_CHANNEL_NAME = immortal(re.compile(r"[a-z][a-z0-9_-]*\Z"))


@dataclass(frozen=True, slots=True)
class ChannelSetting:
    """A setting a channel reads — an account id, a token, a sender number —
    so ``hyper doctor`` can say which are missing before a page is sent.

    ``name`` is a HyperDjango setting name (Django settings, the
    ``HYPER_<NAME>`` environment variable or ``.env``); a ``secret`` one is
    never printed, only whether it is set. :func:`register_channel` declares
    each one to the settings framework (:meth:`declare`), which is what makes
    every tier read it: undeclared, a name resolves only from Django settings,
    whatever the operator exported."""

    name: str
    help: str = ""
    required: bool = True
    secret: bool = False

    def __post_init__(self) -> None:
        if not _SETTING_NAME.match(self.name):
            raise ValueError(
                f"channel setting {self.name!r} is not a setting name "
                f"(UPPER_CASE letters, digits and underscores)"
            )

    def declare(self) -> None:
        """Declare the setting (text, default "": not set) so the environment,
        ``.env`` and Django settings all resolve it. A name the platform or
        another channel already declared keeps that declaration: a channel
        reading a platform setting reads it as the platform defines it."""
        if self.name in SETTING_DEFINITIONS:
            return
        register_setting(
            SettingDefinition(
                name=self.name, type=str, default="", description=self.help
            )
        )

    def value(self) -> str:
        """The configured value, or "" when it is not set."""
        configured = get_setting(self.name)
        return "" if configured is None else str(configured)


class ChannelAdapter(Protocol):
    """A channel a message can be sent on, through one provider.

    ``name`` is the channel KIND (``sms``) — what a contact method stores —
    and ``provider`` names this adapter among the channel's providers
    (``twilio``); a channel may have several, tried in order."""

    @property
    def name(self) -> str: ...

    @property
    def provider(self) -> str: ...

    @property
    def capabilities(self) -> frozenset[ChannelCapability]:
        """What it can do; SEND always."""
        ...

    @property
    def settings(self) -> tuple[ChannelSetting, ...]:
        """The settings it reads (none for the email channel)."""
        ...

    @property
    def address_grammar(self) -> str:
        """The addresses it takes, in words: what ``checked_address``
        accepts, as an operator and a person adding a contact read it."""
        ...

    def checked_address(self, address: str) -> str:
        """The address as stored (normalised), or ``ValueError`` naming why
        it cannot be one."""
        ...

    async def send(self, request: MessageRequest) -> MessageOutcome: ...


@dataclass(frozen=True, slots=True)
class InboundMessage:
    """One message a person sent back through a channel, as its provider's
    verified callback states it."""

    #: Who sent it, as the channel spells addresses (``checked_address``).
    address: str
    text: str
    #: The provider id of OUR message it answers, when the provider threads
    #: replies; "" when it does not (an SMS reply usually does not).
    in_reply_to: str = ""
    #: The provider's own id for this inbound message: what makes acting on
    #: it exactly once possible (:class:`InboundReceipt`). A message without
    #: one is never acted on ("unidentified").
    provider_message_id: str = ""


class InboundRefused(ValueError):
    """A provider callback — a reply or a delivery receipt — that could not
    be verified: a missing or wrong signature, a malformed body (401).
    Nothing in it is acted on."""


@runtime_checkable
class InboundChannelAdapter(ChannelAdapter, Protocol):
    """A channel that declares INBOUND: it turns its provider's callback
    into the messages it carries, VERIFYING it first (the provider's
    signature is the credential — the route that receives it has no other),
    each with the provider's own id (``provider_message_id``): the platform
    acts on an id once, so a retried or replayed callback acts no second
    time, and a message with no id is not acted on."""

    async def parse_inbound(self, request: Request) -> tuple[InboundMessage, ...]:
        """The messages the callback carries, or :class:`InboundRefused`."""
        ...


@dataclass(frozen=True, slots=True)
class DeliveryReceipt:
    """A provider's later word on one message it sent, as its verified
    callback states it: the provider's id for OUR message (what the send
    recorded as ``provider_message_id``) and whether it arrived."""

    provider_message_id: str
    delivered: bool


@runtime_checkable
class ReceiptChannelAdapter(ChannelAdapter, Protocol):
    """A channel that declares RECEIPTS: it turns its provider's delivery
    callback into the receipts it carries, VERIFYING it first (the
    provider's signature is the route's only credential, as for inbound
    messages). :func:`mount_receipt_routes` records each one
    (:func:`record_receipt`)."""

    async def parse_receipts(self, request: Request) -> tuple[DeliveryReceipt, ...]:
        """The receipts the callback carries, or :class:`InboundRefused`."""
        ...


@dataclass(frozen=True, slots=True)
class EmailChannel:
    """Email through the platform mail backend (``hyperdjango.mail``):
    accepted by the server is SENT; refused is a RETRY."""

    name: str = EMAIL_CHANNEL
    provider: str = "mail"
    capabilities: frozenset[ChannelCapability] = frozenset(
        {ChannelCapability.SEND, ChannelCapability.VERIFICATION}
    )
    #: The mail backend's own settings are the platform's (``EMAIL_*``).
    settings: tuple[ChannelSetting, ...] = ()
    address_grammar: str = "an email address"

    def checked_address(self, address: str) -> str:
        if not is_valid_email(address):
            raise ValueError(f"{address!r} is not an email address")
        return address

    async def send(self, request: MessageRequest) -> MessageOutcome:
        accepted = await EmailMessage(
            subject=request.subject,
            body=request.body,
            recipients=[request.address],
        ).send()
        if accepted:
            return MessageOutcome(OutcomeKind.SENT)
        return MessageOutcome(OutcomeKind.RETRY, detail="the mail server refused it")


_CHANNELS: Registry[str, ChannelAdapter] = Registry(
    subject="message channel", call="register_channel"
)


def _key(channel: str, provider: str) -> str:
    return f"{channel}/{provider}"


def register_channel(
    adapter: ChannelAdapter, *, replace: bool = False
) -> ChannelAdapter:
    """Make ``adapter`` a provider of its channel: contacts can be added and
    messages sent on the channel, and a send tries its providers in order
    (:func:`channel_providers`).

    Its declaration is checked here, by name: a channel and a provider name
    of lowercase letters, digits, ``-`` and ``_`` (at most :data:`CHANNEL_MAX`
    and :data:`PROVIDER_MAX`); SEND among its capabilities; its settings named
    once each; an address grammar to show. A second adapter of one channel
    AND provider is refused unless ``replace``."""
    name = adapter.name
    if not 1 <= len(name) <= CHANNEL_MAX or not _CHANNEL_NAME.match(name):
        raise ValueError(
            f"channel name {name!r}: 1 to {CHANNEL_MAX} lowercase letters, "
            f"digits, '-' and '_', starting with a letter"
        )
    provider = adapter.provider
    if not 1 <= len(provider) <= PROVIDER_MAX or not _CHANNEL_NAME.match(provider):
        raise ValueError(
            f"channel {name!r}: provider name {provider!r}: 1 to {PROVIDER_MAX} "
            f"lowercase letters, digits, '-' and '_', starting with a letter"
        )
    if ChannelCapability.SEND not in adapter.capabilities:
        raise ValueError(f"channel {name!r} does not declare SEND")
    setting_names = [setting.name for setting in adapter.settings]
    if len(set(setting_names)) != len(setting_names):
        raise ValueError(f"channel {name!r} declares a setting twice")
    if not adapter.address_grammar:
        raise ValueError(f"channel {name!r} declares no address grammar")
    if ChannelCapability.INBOUND in adapter.capabilities and not isinstance(
        adapter, InboundChannelAdapter
    ):
        raise ValueError(
            f"channel {name!r} declares INBOUND but has no parse_inbound(request)"
        )
    if ChannelCapability.RECEIPTS in adapter.capabilities and not isinstance(
        adapter, ReceiptChannelAdapter
    ):
        raise ValueError(
            f"channel {name!r} declares RECEIPTS but has no parse_receipts(request)"
        )
    for setting in adapter.settings:
        setting.declare()
    return _CHANNELS.register(_key(name, provider), adapter, replace=replace)


def unregister_channel(name: str, provider: str | None = None) -> bool:
    """Uninstall one provider of the channel ``name``, or every one; whether
    any was installed. A contact method on a channel with no provider left is
    reached by nothing (``hyper doctor`` names the page rules that message
    one)."""
    keys = [
        key
        for key in _CHANNELS.names()
        if _CHANNELS[key].name == name
        and (provider is None or _CHANNELS[key].provider == provider)
    ]
    for key in keys:
        _CHANNELS.unregister(key)
    return bool(keys)


def channel_providers(channel: str) -> tuple[ChannelAdapter, ...]:
    """The providers of ``channel`` in the order a send tries them: the order
    ``MESSAGE_PROVIDER_ORDER`` names for the channel (providers it does not
    name follow), else registration order. Provider choice is data — a
    setting and the installed plugins — never code."""
    _discover_channels()
    installed = [
        _CHANNELS[key] for key in _CHANNELS.names() if _CHANNELS[key].name == channel
    ]
    order_setting = get_setting("MESSAGE_PROVIDER_ORDER")
    preferred = list(order_setting.get(channel, ())) if order_setting else []
    rank = {name: i for i, name in enumerate(preferred)}
    return tuple(
        sorted(
            installed,
            key=lambda adapter: rank.get(adapter.provider, len(rank)),
        )
    )


#: The entry-point group a distribution declares its channel plugins in --
#: named after the module that discovers them, as ``hyperdjango.commands``
#: and ``hyperdjango.doctor`` are; never ``hyperdjango.channels`` (the
#: WebSocket pub/sub module's name).
CHANNEL_ENTRY_POINT_GROUP = "hyperdjango.messaging"


@dataclass(slots=True)
class _ChannelDiscovery:
    """Whether the channel plugins were imported in this process, and which
    would not import."""

    done: bool = False
    failures: tuple[EntryPointFailure, ...] = ()


_discovery = _ChannelDiscovery()
_discovery_lock = threading.Lock()


def _discover_channels() -> None:
    """Import every ``hyperdjango.messaging`` entry point's module,
    once per process, before the first lookup answers: importing it is what
    registers its channels (:func:`hyperdjango.entrypoints.discover_entry_points`).
    A module that will not import is recorded
    (:func:`channel_discovery_failures`, which ``hyper doctor`` reports), and
    every other plugin still loads."""
    if _discovery.done:
        return
    with _discovery_lock:
        if _discovery.done:
            return
        _discovery.failures = discover_entry_points(CHANNEL_ENTRY_POINT_GROUP)
        _discovery.done = True


def channel_discovery_failures() -> tuple[EntryPointFailure, ...]:
    """The channel plugins that would not import, after discovery."""
    _discover_channels()
    return _discovery.failures


def channel_names() -> tuple[str, ...]:
    """Every installed channel's name, sorted: what a contact method, a
    message or a configuration that names a channel may name."""
    _discover_channels()
    return tuple(sorted({_CHANNELS[key].name for key in _CHANNELS.names()}))


def installed_channels() -> tuple[ChannelAdapter, ...]:
    """Every installed provider, by channel and then in the order a send
    tries them: what ``hyper doctor`` lists."""
    return tuple(
        adapter for channel in channel_names() for adapter in channel_providers(channel)
    )


def channel_capabilities(channel: str) -> frozenset[ChannelCapability]:
    """What ``channel`` can do: what any of its providers declares."""
    found: set[ChannelCapability] = set()
    for adapter in channel_providers(channel):
        found.update(adapter.capabilities)
    return frozenset(found)


# ── Provider health ──────────────────────────────────────────────────────────
#
# A provider that keeps failing — refusing, timing out, raising — is skipped
# for a while, so a page does not wait on a provider that is down while
# another could send it. In process, per provider; a provider that is the
# only one, or one of several all unhealthy, is still tried.


@dataclass(slots=True)
class _ProviderHealth:
    failures: int = 0
    unhealthy_until: float = 0.0


_health_lock = threading.Lock()
_health: dict[str, _ProviderHealth] = {}


def provider_healthy(channel: str, provider: str) -> bool:
    """Is ``provider`` of ``channel`` in rotation (not cooling down after
    ``MESSAGE_PROVIDER_FAILURES`` failures in a row)?"""
    with _health_lock:
        state = _health.get(_key(channel, provider))
        return state is None or state.unhealthy_until <= time.monotonic()


def _note_provider(channel: str, provider: str, *, sent: bool) -> None:
    key = _key(channel, provider)
    with _health_lock:
        state = _health.setdefault(key, _ProviderHealth())
        if sent:
            state.failures = 0
            state.unhealthy_until = 0.0
        else:
            state.failures += 1
            if state.failures >= int(get_setting("MESSAGE_PROVIDER_FAILURES")):
                state.unhealthy_until = time.monotonic() + float(
                    get_setting("MESSAGE_PROVIDER_COOLDOWN_SECONDS")
                )
                state.failures = 0
        healthy = state.unhealthy_until <= time.monotonic()
    _provider_healthy.set_tuple((channel, provider), 1 if healthy else 0)


register_channel(EmailChannel())


# ── Installation ─────────────────────────────────────────────────────────────


class MessagingNotInstalled(RuntimeError):
    """A message sent before :func:`install_messaging` named its queue."""


class ContactRefused(ValueError):
    """A contact method or a message that cannot be as stated (400)."""


class VerificationThrottled(ValueError):
    """Too many verification codes sent to one address lately (429)."""


register_exception_status(ContactRefused, 400, safe_detail=True)
register_exception_status(InboundRefused, 401, safe_detail=True)
register_exception_status(VerificationThrottled, 429, safe_detail=True)


@dataclass(frozen=True, slots=True)
class _Installed:
    # The queue's interface (hyperdjango.queueing): naming JobQueue in a
    # dataclass field would load the job engine whenever this module loads.
    queue: Queue
    max_attempts: int
    #: The send job's retry budget and first delay (doubling from there).
    job_attempts: int
    retry_delay_seconds: float
    timeout_seconds: float
    code_key: bytes


@dataclass(slots=True)
class _Slot:
    installed: _Installed | None = None


_slot = _Slot()

_sends_total = _tel_metrics.CounterVec(
    "hyperdjango_message_attempts_total",
    "Message send tries, by channel, provider and outcome.",
    label_names=("channel", "provider", "outcome"),
)
_provider_healthy = _tel_metrics.GaugeVec(
    "hyperdjango_message_provider_healthy",
    "1 while a channel's provider is in rotation, 0 while it cools down after "
    "MESSAGE_PROVIDER_FAILURES failures in a row.",
    label_names=("channel", "provider"),
)
_receipts_total = _tel_metrics.CounterVec(
    "hyperdjango_message_receipts_total",
    "A provider's later word on a sent message, by channel and result: "
    "delivered, failed, unmatched (no sent message carried that id), or "
    "refused (a receipt callback that could not be verified).",
    label_names=("channel", "result"),
)
_send_seconds = _tel_metrics.HistogramVec(
    "hyperdjango_message_send_duration_seconds",
    "How long a channel's provider took to answer one try (a timeout and an "
    "error included), by channel and provider.",
    label_names=("channel", "provider"),
)


def _count_dead_lettered() -> None:
    deadletters.count_dead_lettered(deadletters.DeadLetterSubsystem.MESSAGING)


def install_messaging(
    queue: JobQueue,
    *,
    max_attempts: int = 5,
    retry_delay_seconds: float = 10.0,
    timeout_seconds: float = 15.0,
) -> None:
    """Send messages through ``queue`` (its database is where deliveries
    live): at most ``max_attempts`` attempts each, ``retry_delay_seconds``
    before the first retry (doubling), each bounded by ``timeout_seconds``."""
    if (
        max_attempts < 1
        or not (math.isfinite(retry_delay_seconds) and retry_delay_seconds > 0)
        or timeout_seconds <= 0
    ):
        raise ValueError(
            "attempts >= 1, a finite, positive retry delay (seconds) and timeout"
        )
    existing = _slot.installed
    if existing is not None:
        if existing.queue is queue:
            return
        raise RuntimeError("messaging is installed on another queue already")
    # Resolving the job class registers it in this process now, so a worker
    # that claims a pending send before any message is sent here runs it.
    logger.info(
        "messaging: sends are {job} on queue {queue}",
        job=job_name_of(DeliverMessage),
        queue=queue.name,
    )
    _slot.installed = _Installed(
        queue=queue,
        max_attempts=max_attempts,
        # Headroom over max_attempts: a lost worker also spends a job attempt,
        # and the delivery row decides when to stop.
        job_attempts=max_attempts + 4,
        retry_delay_seconds=float(retry_delay_seconds),
        timeout_seconds=timeout_seconds,
        code_key=signing_key(get_setting("SECRET_KEY")),
    )


async def _enqueue_delivery(installed: _Installed, delivery_id: int) -> None:
    """The send job for ``delivery_id``, on the caller's transaction when
    one is open (exponential backoff from ``retry_delay_seconds``)."""
    await installed.queue.enqueue(
        DeliverMessage,
        max_attempts=installed.job_attempts,
        retry_delay_seconds=installed.retry_delay_seconds,
        delivery_id=delivery_id,
    )


def messaging_installed() -> bool:
    """Whether :func:`install_messaging` has named the queue sends run on --
    what a layer that sends through messaging (a notification's email) checks
    before it offers to."""
    return _slot.installed is not None


def _installed() -> _Installed:
    installed = _slot.installed
    if installed is None:
        raise MessagingNotInstalled(
            "messaging is not installed: call install_messaging(queue) at boot"
        )
    return installed


def _adapter(channel: str) -> ChannelAdapter:
    """The channel's first provider: what checks an address for it."""
    providers = channel_providers(channel)
    if not providers:
        raise ContactRefused(f"no message channel {channel!r} is registered")
    return providers[0]


# ── Contacts ─────────────────────────────────────────────────────────────────


async def add_contact(
    user_id: int, channel: str, address: str, *, label: str = "", db: Database
) -> ContactMethod:
    """A new, unverified contact method of ``user_id`` (the existing one
    when that address is already theirs on that channel)."""
    adapter = _adapter(channel)
    try:
        normal = adapter.checked_address(address)
    except ValueError as exc:
        raise ContactRefused(str(exc)) from None
    if len(normal) > ADDRESS_MAX or len(label) > LABEL_MAX:
        raise ContactRefused("the address or label is too long")
    existing = (
        await ContactMethod.objects.using(db)
        .filter(user_id=user_id, channel=channel, address=normal)
        .first()
    )
    if existing is not None:
        return existing
    held = await ContactMethod.objects.using(db).filter(user_id=user_id).count()
    if held >= CONTACTS_PER_USER_MAX:
        raise ContactRefused(
            f"at most {CONTACTS_PER_USER_MAX} contact methods per person; "
            f"remove one to add another"
        )
    contact = ContactMethod(
        user_id=user_id, channel=channel, address=normal, label=label
    )
    await contact.save(db=db)
    return contact


_CODE_SPACE = 10**CODE_DIGITS
_CODE_LIMIT = (2**32 // _CODE_SPACE) * _CODE_SPACE


def _new_code() -> str:
    """A uniform ``CODE_DIGITS``-digit code from the thread's own generator
    (the platform's entropy authority), drawn by rejection — no modulo bias."""
    while True:
        drawn = int.from_bytes(token_bytes(4), "big")
        if drawn < _CODE_LIMIT:
            return f"{drawn % _CODE_SPACE:0{CODE_DIGITS}d}"


def _code_hash(key: bytes, contact_id: int, code: str) -> str:
    return hmac_sha256_hex(key, f"{contact_id}:{code}".encode())


async def start_verification(
    contact_id: int, *, at: datetime | None = None, db: Database
) -> MessageDelivery:
    """Send ``contact_id`` a fresh code (valid :data:`CODE_TTL`); an earlier
    code stops working.

    Under the contact's row lock, so two at once are one after the other —
    the code stored is the code of the message sent last. At most
    :data:`CODE_SENDS_PER_WINDOW` codes per :data:`CODE_SEND_WINDOW`
    (:class:`VerificationThrottled`, 429): an address anyone may add is not a
    way to make this deployment mail, text or call it without end."""
    installed = _installed()
    now = at if at is not None else utc_now()
    code = _new_code()
    async with db.transaction():
        contact = (
            await ContactMethod.objects.using(db)
            .filter(id=contact_id)
            .select_for_update()
            .first()
        )
        if contact is None:
            raise ContactRefused(f"no contact method {contact_id}")
        _adapter(contact.channel)
        if ChannelCapability.VERIFICATION not in channel_capabilities(contact.channel):
            raise ContactRefused(
                f"channel {contact.channel!r} cannot carry a verification code"
            )
        recent = (
            await MessageDelivery.objects.using(db)
            .filter(
                contact_method_id=contact.id,
                purpose="contact.verify",
                created_at__gte=now - CODE_SEND_WINDOW,
            )
            .count()
        )
        if recent >= CODE_SENDS_PER_WINDOW:
            raise VerificationThrottled(
                f"at most {CODE_SENDS_PER_WINDOW} codes per "
                f"{naturaldelta(delta_seconds(CODE_SEND_WINDOW), style=DeltaStyle.EXACT)} to one address"
            )
        sends = contact.code_sends + 1
        await (
            authority_objects(ContactMethod, _THIS)
            .using(db)
            .filter(id=contact.id)
            .update(
                code_hash=_code_hash(installed.code_key, contact.id, code),
                code_expires_at=now + CODE_TTL,
                code_tries=0,
                code_sends=sends,
            )
        )
        delivery = await send_message(
            contact,
            purpose="contact.verify",
            subject="Your verification code",
            body=f"Your verification code is {code}. It expires in "
            f"{naturaldelta(delta_seconds(CODE_TTL), style=DeltaStyle.EXACT)}.",
            idempotency_key=f"contact.verify:{contact.id}:{sends}",
            require_verified=False,
            db=db,
        )
    return delivery


async def confirm_verification(
    contact_id: int, code: str, *, at: datetime | None = None, db: Database
) -> bool:
    """Whether ``code`` is the contact's live code; True marks it verified.
    Each wrong code spends one of :data:`CODE_MAX_TRIES`."""
    installed = _installed()
    now = at if at is not None else utc_now()
    async with db.transaction():
        contact = (
            await ContactMethod.objects.using(db)
            .filter(id=contact_id)
            .select_for_update()
            .first()
        )
        if contact is None:
            raise ContactRefused(f"no contact method {contact_id}")
        live = (
            contact.code_hash
            and contact.code_expires_at is not None
            and now < contact.code_expires_at
            and contact.code_tries < CODE_MAX_TRIES
        )
        if not live:
            return False
        contacts = (
            authority_objects(ContactMethod, _THIS).using(db).filter(id=contact.id)
        )
        if not hmac.compare_digest(
            contact.code_hash, _code_hash(installed.code_key, contact.id, code)
        ):
            await contacts.update(code_tries=F("code_tries") + 1)
            return False
        await contacts.update(
            verified_at=now, code_hash="", code_expires_at=None, code_tries=0
        )
    return True


# ── Sending ──────────────────────────────────────────────────────────────────


async def send_message(
    contact: ContactMethod,
    *,
    purpose: str,
    subject: str,
    body: str,
    idempotency_key: str,
    require_verified: bool = True,
    db: Database,
) -> MessageDelivery:
    """Write the delivery of one message to ``contact`` and enqueue its send,
    in the caller's transaction on ``db``; the existing delivery when that
    key was sent before (nothing new is enqueued)."""
    installed = _installed()
    _adapter(contact.channel)
    if require_verified and not contact.verified:
        raise ContactRefused(f"contact method {contact.id} is not verified")
    if not 1 <= len(idempotency_key) <= KEY_MAX:
        raise ContactRefused(f"an idempotency key is 1 to {KEY_MAX} characters")
    if not 1 <= len(purpose) <= PURPOSE_MAX:
        raise ContactRefused(f"a purpose is 1 to {PURPOSE_MAX} characters")
    if len(subject) > SUBJECT_MAX or len(body) > BODY_MAX:
        raise ContactRefused("the subject or body is too long")
    tenant = get_tenant()
    rows = authority_objects(MessageDelivery, _THIS).using(db)
    made = await rows.bulk_create(
        [
            MessageDelivery(
                idempotency_key=idempotency_key,
                purpose=purpose,
                contact_method_id=contact.id,
                user_id=contact.user_id,
                channel=contact.channel,
                address=contact.address,
                subject=subject,
                body=body,
                tenant_kind=None if tenant is None else tenant.kind,
                tenant_id=None if tenant is None else tenant.tenant_id,
            )
        ],
        ignore_conflicts=True,
        unique_fields=("idempotency_key",),
    )
    if made and made[0].id is not None:
        await _enqueue_delivery(installed, made[0].id)
        return made[0]
    existing = (
        await MessageDelivery.objects.using(db)
        .filter(idempotency_key=idempotency_key)
        .first()
    )
    assert existing is not None  # the conflict that skipped the insert
    return existing


class _RetryLater(Exception):
    """The send should be tried again after the queue's backoff."""


_FINAL = frozenset(
    {
        DeliveryState.SENT,
        DeliveryState.DELIVERED,
        DeliveryState.FAILED,
        DeliveryState.DEAD_LETTERED,
    }
)


@dataclass(frozen=True, slots=True)
class _Try:
    """One provider's answer to one attempt."""

    provider: str
    outcome: AttemptOutcome
    answer: MessageOutcome | None
    detail: str
    took_ms: int


async def _try_provider(
    adapter: ChannelAdapter, request: MessageRequest, installed: _Installed
) -> _Try:
    started = time.monotonic()
    try:
        outcome = await asyncio.wait_for(
            adapter.send(request), installed.timeout_seconds
        )
    except TimeoutError:
        took = int((time.monotonic() - started) * 1000)
        return _Try(
            adapter.provider,
            AttemptOutcome.TIMEOUT,
            None,
            f"no answer in {installed.timeout_seconds}s",
            took,
        )
    # blind-except: whatever an adapter raises is that try's outcome —
    # recorded, then the next provider or a retry; the delivery must never be
    # lost to it.
    except Exception as exc:
        took = int((time.monotonic() - started) * 1000)
        return _Try(
            adapter.provider,
            AttemptOutcome.ERROR,
            None,
            f"{type(exc).__name__}: {exc}",
            took,
        )
    took = int((time.monotonic() - started) * 1000)
    kind = {
        OutcomeKind.SENT: AttemptOutcome.SENT,
        OutcomeKind.RETRY: AttemptOutcome.RETRY,
        OutcomeKind.PERMANENT: AttemptOutcome.PERMANENT,
    }[outcome.kind]
    return _Try(adapter.provider, kind, outcome, outcome.detail, took)


async def _attempt(delivery: MessageDelivery, installed: _Installed) -> list[_Try]:
    """One attempt: the channel's providers in order — those in rotation,
    or every one when none is — until one sends it. A provider that refuses,
    times out or raises hands the message to the next (failover)."""
    providers = channel_providers(delivery.channel)
    if not providers:
        return [
            _Try(
                "",
                AttemptOutcome.PERMANENT,
                None,
                f"no channel {delivery.channel!r}",
                0,
            )
        ]
    in_rotation = [
        adapter
        for adapter in providers
        if provider_healthy(delivery.channel, adapter.provider)
    ]
    request = MessageRequest(
        delivery_id=delivery.id,
        idempotency_key=delivery.idempotency_key,
        channel=delivery.channel,
        address=delivery.address,
        subject=delivery.subject,
        body=delivery.body,
    )
    tries: list[_Try] = []
    for adapter in in_rotation or list(providers):
        done = await _try_provider(adapter, request, installed)
        tries.append(done)
        _note_provider(
            delivery.channel, adapter.provider, sent=done.outcome is AttemptOutcome.SENT
        )
        _sends_total.inc_tuple((delivery.channel, adapter.provider, done.outcome.value))
        _send_seconds.observe_tuple(
            (delivery.channel, adapter.provider), done.took_ms / 1000
        )
        if done.outcome is AttemptOutcome.SENT:
            break
    return tries


async def deliver_message(delivery_id: int) -> str:
    """The send job's work: one attempt of one delivery, its outcome recorded."""
    installed = _installed()
    db = installed.queue.db
    delivery = await MessageDelivery.objects.using(db).filter(id=delivery_id).first()
    if delivery is None or delivery.state in _FINAL:
        return "settled"
    rows = authority_objects(MessageDelivery, _THIS).using(db)
    if delivery.attempts >= installed.max_attempts:
        # Its attempts were counted but the last one's outcome never recorded
        # (a failure of ours after the send): spent, so it is dead — said so.
        await rows.filter(id=delivery.id).update(
            state=DeliveryState.DEAD_LETTERED,
            last_error=(delivery.last_error or "the last attempt's outcome was lost")[
                :DETAIL_MAX
            ],
            settled_at=utc_now(),
        )
        await db.defer_effect(_count_dead_lettered)
        return "dead_lettered"
    n = delivery.attempts + 1
    await rows.filter(id=delivery.id).update(state=DeliveryState.SENDING, attempts=n)
    tries = await _attempt(delivery, installed)
    last = tries[-1]
    # Every provider's word, in order: what the delivery's last_error says
    # when none sent it.
    detail = "; ".join(
        f"{t.provider}: {t.detail}" if len(tries) > 1 and t.provider else t.detail
        for t in tries
    )
    now = utc_now()
    async with db.transaction():
        await (
            authority_objects(MessageAttempt, _THIS)
            .using(db)
            .bulk_create(
                [
                    MessageAttempt(
                        delivery_id=delivery.id,
                        n=n,
                        provider=t.provider,
                        outcome=t.outcome,
                        detail=t.detail[:DETAIL_MAX],
                        duration_ms=t.took_ms,
                    )
                    for t in tries
                ],
                ignore_conflicts=True,
                unique_fields=("delivery_id", "n", "provider"),
            )
        )
        if last.outcome is AttemptOutcome.SENT:
            assert last.answer is not None
            await rows.filter(id=delivery.id).update(
                state=DeliveryState.SENT,
                provider=last.provider,
                provider_message_id=last.answer.provider_message_id[:PROVIDER_ID_MAX],
                sent_at=now,
                last_error="",
                body="",
            )
            return "sent"
        # Refused for good by EVERY provider tried: no attempt will change it.
        refused_everywhere = all(t.outcome is AttemptOutcome.PERMANENT for t in tries)
        if refused_everywhere or n >= installed.max_attempts:
            # The body stays (encrypted): a dead letter is retried with it.
            await rows.filter(id=delivery.id).update(
                state=DeliveryState.DEAD_LETTERED,
                last_error=detail[:DETAIL_MAX],
                settled_at=now,
            )
            await db.defer_effect(_count_dead_lettered)
            logger.warning(
                "message {id} ({channel}) dead after {n} attempt(s): {detail}",
                id=delivery.id,
                channel=delivery.channel,
                n=n,
                detail=detail,
            )
            return "dead_lettered"
        await rows.filter(id=delivery.id).update(
            state=DeliveryState.QUEUED, last_error=detail[:DETAIL_MAX]
        )
    raise _RetryLater(detail)


async def record_receipt(
    channel: str, provider_message_id: str, *, delivered: bool, db: Database
) -> bool:
    """A provider's later word on a SENT message; whether one matched. A
    channel that does not declare RECEIPTS has none to give (ContactRefused)."""
    _adapter(channel)
    if ChannelCapability.RECEIPTS not in channel_capabilities(channel):
        raise ContactRefused(f"channel {channel!r} declares no delivery receipts")
    if not provider_message_id:
        return False
    moved = await (
        authority_objects(MessageDelivery, _THIS)
        .using(db)
        .filter(
            channel=channel,
            provider_message_id=provider_message_id,
            state=DeliveryState.SENT,
        )
        .update(
            state=DeliveryState.DELIVERED if delivered else DeliveryState.FAILED,
            settled_at=utc_now(),
        )
    )
    result = "unmatched" if not moved else "delivered" if delivered else "failed"

    def count() -> None:
        _receipts_total.inc_tuple((channel, result))

    # Counted when the receipt's write commits, never for one rolled back.
    await db.defer_effect(count)
    return moved > 0


# ── Inbound: a person answering through the channel ─────────────────────────
#
# A provider calls back with what a person sent (a reply to a page, "ack").
# The channel's plugin VERIFIES the callback and turns it into
# InboundMessages; the platform turns each into the person's VERIFIED contact
# method and the delivery it answers, and hands it to the handler the
# delivery's PURPOSE registered (``on_inbound``) — the application decides
# what a reply means. Nothing is acted on for a message no verified contact
# sent.

#: The most messages one provider callback may carry; past it the callback
#: is refused (a provider batches a handful; nobody sends thousands).
INBOUND_MESSAGES_MAX = 100

#: How long after a message a reply that does not say which one it answers
#: is taken to answer it: the contact's newest delivery in this window.
INBOUND_REPLY_WINDOW = timedelta(hours=24)


@dataclass(frozen=True, slots=True)
class InboundReply:
    """A reply resolved to its sender and to the message it answers."""

    channel: str
    provider: str
    #: The verified contact method it came from: its ``user_id`` is who acts.
    contact: ContactMethod
    #: The delivery it answers, or None when none is known.
    delivery: MessageDelivery | None
    text: str


type InboundHandler = Callable[[InboundReply, Database], Awaitable[str]]

_INBOUND: Registry[str, InboundHandler] = Registry(
    subject="inbound message handler", call="on_inbound"
)


def on_inbound(
    purpose: str, handler: InboundHandler, *, replace: bool = False
) -> InboundHandler:
    """Hand replies to deliveries of ``purpose`` to ``handler``; what it
    returns names what it did (``"ack"``, ``"ignored"``) and is counted."""
    return _INBOUND.register(purpose, handler, replace=replace)


_inbound_total = _tel_metrics.CounterVec(
    "hyperdjango_message_inbound_total",
    "Inbound messages, by channel and result: refused (an unverifiable "
    "callback), unidentified (the provider gave it no usable id), unknown (no "
    "verified contact sent it), unhandled (no handler for what it answers), "
    "duplicate (its id was acted on already), or what the handler did.",
    label_names=("channel", "result"),
)


async def _answered(
    channel: str, contacts: list[ContactMethod], in_reply_to: str, db: Database
) -> MessageDelivery | None:
    ids = [c.id for c in contacts]
    rows = MessageDelivery.objects.using(db).filter(
        channel=channel, contact_method_id__in=ids
    )
    if in_reply_to:
        threaded = await rows.filter(provider_message_id=in_reply_to).first()
        if threaded is not None:
            return threaded
    return (
        await rows.filter(
            state__in=[DeliveryState.SENT, DeliveryState.DELIVERED],
            sent_at__gte=utc_now() - INBOUND_REPLY_WINDOW,
        )
        .order_by("-sent_at", "-id")
        .first()
    )


async def receive_inbound(
    channel: str,
    provider: str,
    messages: tuple[InboundMessage, ...],
    *,
    db: Database,
) -> list[str]:
    """Resolve each message to the verified contact that sent it and the
    delivery it answers, and hand it to that delivery purpose's handler.
    One result per message: what the handler did, or why nothing was done.

    A handler acts on a provider message id once: the id is recorded
    (:class:`InboundReceipt`) in the transaction the handler acts in, so a
    callback the provider retries — or a signed one replayed — answers
    ``duplicate`` and acts no second time; two copies racing meet the
    receipt's unique key and the loser's transaction (its effects with it)
    rolls back. A message the provider gave no id is ``unidentified``."""
    adapter = _adapter(channel)
    results: list[str] = []
    for message in messages:
        if not 0 < len(message.provider_message_id) <= PROVIDER_ID_MAX:
            results.append("unidentified")
            continue
        try:
            address = adapter.checked_address(message.address)
        except ValueError:
            results.append("unknown")
            continue
        contacts = [
            c
            for c in await ContactMethod.objects.using(db)
            .filter(channel=channel, address=address)
            .all()
            if c.verified
        ]
        if not contacts:
            results.append("unknown")
            continue
        delivery = await _answered(channel, contacts, message.in_reply_to, db)
        if delivery is not None:
            contact = next(c for c in contacts if c.id == delivery.contact_method_id)
        elif len(contacts) == 1:
            contact = contacts[0]
        else:
            # Several people share this address and nothing says whose
            # message this answers: acting for one of them would be a guess.
            results.append("unknown")
            continue
        handler = _INBOUND.get(delivery.purpose) if delivery is not None else None
        if handler is None:
            results.append("unhandled")
            continue
        reply = InboundReply(channel, provider, contact, delivery, message.text)
        async with db.transaction():
            seen = await (
                InboundReceipt.objects.using(db)
                .filter(
                    channel=channel,
                    provider=provider,
                    provider_message_id=message.provider_message_id,
                )
                .exists()
            )
            if seen:
                results.append("duplicate")
                continue
            result = await handler(reply, db)
            await InboundReceipt(
                channel=channel,
                provider=provider,
                provider_message_id=message.provider_message_id,
                result=result[:PURPOSE_MAX],
            ).save(db=db)
        results.append(result)
    for result in results:
        _inbound_total.inc_tuple((channel, result))
    return results


#: Where :func:`mount_inbound_routes` mounts the provider callbacks.
INBOUND_PREFIX = "/messaging/inbound"


def mount_inbound_routes(app: HyperApp, *, db: Database | None = None) -> str:
    """Mount ``POST /messaging/inbound/{channel}/{provider}``, where a
    channel's provider delivers what people sent. The provider's signature,
    checked by the channel's ``parse_inbound``, is the request's only
    credential, so the route carries no session and is exempt from CSRF:
    returns the prefix for the application's ``csrf_exempt_prefixes``.

    404 for a channel provider that is not installed or takes no inbound
    messages; 401 for a callback its channel could not verify (recorded as a
    security event); otherwise 200 with one result per message."""

    @app.post(INBOUND_PREFIX + "/{channel}/{provider}")
    async def inbound_callback(request: Request, channel: str, provider: str):
        adapter = _CHANNELS.get(_key(channel, provider))
        if adapter is None or not isinstance(adapter, InboundChannelAdapter):
            return Response.error(404, "Not Found")
        if ChannelCapability.INBOUND not in adapter.capabilities:
            return Response.error(404, "Not Found")
        try:
            messages = await adapter.parse_inbound(request)
            if len(messages) > INBOUND_MESSAGES_MAX:
                raise InboundRefused(
                    f"{len(messages)} messages in one callback; at most "
                    f"{INBOUND_MESSAGES_MAX}"
                )
        except InboundRefused as exc:
            _inbound_total.inc_tuple((channel, "refused"))
            await arecord_security_event(
                SecurityEvent.INVALID_TOKEN,
                request,
                detail=f"inbound callback for {channel}/{provider}: {exc}",
            )
            return Response.error(401, "the callback could not be verified")
        results = await receive_inbound(
            channel, provider, messages, db=db if db is not None else get_db()
        )
        return Response.json({"received": len(messages), "results": results})

    return INBOUND_PREFIX


#: Where :func:`mount_receipt_routes` mounts the providers' delivery callbacks.
RECEIPT_PREFIX = "/messaging/receipts"
#: The most receipts one callback may carry.
RECEIPTS_PER_CALLBACK_MAX = INBOUND_MESSAGES_MAX


def mount_receipt_routes(app: HyperApp, *, db: Database | None = None) -> str:
    """Mount ``POST /messaging/receipts/{channel}/{provider}``, where a
    channel's provider says whether a message it sent arrived. The
    provider's signature, checked by the channel's ``parse_receipts``, is
    the request's only credential, so the route carries no session and is
    exempt from CSRF: returns the prefix for the application's
    ``csrf_exempt_prefixes``.

    404 for a channel provider that is not installed or declares no
    receipts; 401 for a callback its channel could not verify (recorded as
    a security event, counted ``result="refused"``); otherwise 200 with
    whether each receipt matched a sent message (:func:`record_receipt`)."""

    @app.post(RECEIPT_PREFIX + "/{channel}/{provider}")
    async def receipt_callback(request: Request, channel: str, provider: str):
        adapter = _CHANNELS.get(_key(channel, provider))
        if adapter is None or not isinstance(adapter, ReceiptChannelAdapter):
            return Response.error(404, "Not Found")
        if ChannelCapability.RECEIPTS not in adapter.capabilities:
            return Response.error(404, "Not Found")
        try:
            receipts = await adapter.parse_receipts(request)
            if len(receipts) > RECEIPTS_PER_CALLBACK_MAX:
                raise InboundRefused(
                    f"{len(receipts)} receipts in one callback; at most "
                    f"{RECEIPTS_PER_CALLBACK_MAX}"
                )
        except InboundRefused as exc:
            _receipts_total.inc_tuple((channel, "refused"))
            await arecord_security_event(
                SecurityEvent.INVALID_TOKEN,
                request,
                detail=f"receipt callback for {channel}/{provider}: {exc}",
            )
            return Response.error(401, "the callback could not be verified")
        handle = db if db is not None else get_db()
        # bounded: RECEIPTS_PER_CALLBACK_MAX, refused just above.
        results = [
            {
                "id": receipt.provider_message_id,
                "matched": await record_receipt(
                    channel,
                    receipt.provider_message_id,
                    delivered=receipt.delivered,
                    db=handle,
                ),
            }
            for receipt in receipts
        ]
        return Response.json({"received": len(receipts), "results": results})

    return RECEIPT_PREFIX


# ── Dead letters: deliveries that will not be sent ──────────────────────────


#: Why a dead letter whose body was cleared is not sent again.
_NO_BODY = "its body was cleared (sent before it died, or died before bodies were kept)"


@dataclass(frozen=True, slots=True)
class MessageDeadLetters:
    """Messaging's dead letters on ``db`` (``deadletters.DeadLetters``): the
    deliveries that will not be sent -- refused for good, or their attempts
    spent -- of a ``channel`` (``of``), newest first. A retry sends each
    again from a fresh attempt budget, its send enqueued on the installed
    queue in the same transaction; a delivery whose body was cleared is
    refused (there is nothing to send)."""

    FILTER: ClassVar[str] = "channel"
    ORDER: ClassVar[ListOrder] = ListOrder.NEWEST_FIRST
    NOUN: ClassVar[str] = "delivery"
    SUBSYSTEM: ClassVar[deadletters.DeadLetterSubsystem] = (
        deadletters.DeadLetterSubsystem.MESSAGING
    )

    db: Database

    def _dead(self, ids: Sequence[int] | None, of: str | None) -> QuerySet:
        chosen = MessageDelivery.objects.using(self.db).filter(
            state=DeliveryState.DEAD_LETTERED
        )
        if ids is not None:
            chosen = chosen.filter(id__in=list(ids))
        if of is not None:
            chosen = chosen.filter(channel=of)
        return chosen

    async def list(
        self, *, of: str | None = None, limit: int = 100
    ) -> Sequence[MessageDelivery]:
        return (
            await self._dead(None, of).order_by("-settled_at", "-id").limit(limit).all()
        )

    async def retry(
        self,
        ids: Sequence[int] | None,
        *,
        of: str | None = None,
        actor: Actor,
        dry_run: bool = False,
    ) -> RetryOutcome[int]:
        asked = None if ids is None else sorted(set(ids))
        chosen = self._dead(asked, of).order_by("id")
        taken: list[int] = []
        unsendable: dict[int, str] = {}
        if dry_run:
            for delivery in await chosen.limit(MAX_BATCH).all():
                if delivery.body:
                    taken.append(delivery.id)
                else:
                    unsendable[delivery.id] = _NO_BODY
        else:
            installed = _installed()
            rows = authority_objects(MessageDelivery, _THIS).using(self.db)
            async with self.db.transaction():
                for delivery in await chosen.select_for_update().all():
                    if not delivery.body:
                        unsendable[delivery.id] = _NO_BODY
                        continue
                    moved = await rows.filter(
                        id=delivery.id, state=DeliveryState.DEAD_LETTERED
                    ).update(
                        state=DeliveryState.QUEUED,
                        attempts=0,
                        last_error="",
                        settled_at=None,
                    )
                    if moved:
                        await _enqueue_delivery(installed, delivery.id)
                        taken.append(delivery.id)
        states = await states_of(self.db, MessageDelivery._meta.table, asked)
        if taken and not dry_run:
            logger.info(
                "messaging: deliveries {ids} sent again by actor {actor} ({via})",
                ids=taken,
                actor=actor.id,
                via=actor.via,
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

    def describe(self, row: MessageDelivery) -> dict[str, JSONValue]:
        return {
            "id": row.id,
            "channel": row.channel,
            "purpose": row.purpose,
            "attempts": row.attempts,
            "settled_at": None
            if row.settled_at is None
            else format_datetime(row.settled_at),
            "last_error": row.last_error,
        }


@dataclass(frozen=True, slots=True)
class StuckDeliveries:
    """Deliveries waiting unsent past ``MESSAGE_STUCK_SECONDS``: how many,
    the oldest, and the bound they passed."""

    count: int
    oldest: MessageDelivery | None
    after: timedelta


async def stuck_deliveries(
    *, purpose: str | None = None, at: datetime | None = None, db: Database
) -> StuckDeliveries:
    """The deliveries (of ``purpose``, when given) still queued or sending with
    no change for longer than ``MESSAGE_STUCK_SECONDS``: no worker is sending
    them, and nothing has failed yet to say so. A doctor reads this."""
    now = at if at is not None else utc_now()
    after = timedelta(seconds=float(get_setting("MESSAGE_STUCK_SECONDS")))
    waiting = MessageDelivery.objects.using(db).filter(
        state__in=[DeliveryState.QUEUED, DeliveryState.SENDING],
        updated_at__lt=now - after,
    )
    if purpose is not None:
        waiting = waiting.filter(purpose=purpose)
    count = await waiting.count()
    oldest = (
        await waiting.order_by("updated_at", "id")
        .only("id", "channel", "state", "updated_at")
        .first()
        if count
        else None
    )
    return StuckDeliveries(count, oldest, after)


for _cls in (
    MessageRequest,
    MessageOutcome,
    EmailChannel,
    _Installed,
    StuckDeliveries,
    MessageDeadLetters,
):
    pin_class(_cls)
del _cls
