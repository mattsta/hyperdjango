"""Notifications: what a user is told, and how each kind reaches them.

Services kept halves of one feature. A forum kept an inbox — its own table of
replies, mentions and moderator messages, read flags and an unread badge —
with no way for a user to choose how any of it reached them. A help desk kept
the other half — a table of per-event channel preferences (email, in-app,
websocket) — with no inbox for "in-app" to mean anything, an email path that
checked the preference but was never called, and a mention notifier that was
never wired into the comment it described. The platform's own
``realtime.NotificationManager`` was a third copy: an inbox in one process's
memory that a restart emptied and a second server process never saw.

This module is that feature once:

* :class:`Notification` (``hyper_notifications``) — one thing a user was told:
  the recipient (a foreign key to ``hyper_users``), a registered ``kind``, the
  actor who caused it (``SET NULL``: the inbox outlives the account), the
  entity it is about (``target_type`` + ``target_id``, the same
  :class:`~hyperdjango.audit.EntityRef` the activity trail uses), the text, a
  JSONB ``data`` document, ``read_at``, and the tenant it belongs to —
  ``tenant_kind`` beside ``tenant_id``, both ``None`` outside any (NULL
  together, by CHECK), because an organization's id and a plain tenant's are
  different id spaces; every read, the preferences included, matches kind
  AND id. Rows expire by ``Meta.retention``
  (``NOTIFICATION_RETENTION_DAYS``). Its writers are this module and the
  retention sweeper (``Meta.write_authority``).
* :class:`NotificationPreference` (``hyper_notification_preferences``) — per
  user, per tenant, per kind: in-app, email, realtime. A user with no row for
  a kind gets the kind's declared defaults.
* :func:`register_kind` — a kind is declared once (name, label, default
  deliveries); :func:`notify` refuses a kind nobody declared, and the
  preferences a user can set are the declared kinds.
* :func:`notify` — the one verb. For each recipient (never the actor: nobody
  is told about their own action) it resolves the deliveries — the
  recipient's preference for the kind, else the kind's defaults, and only
  those the application offers — and then writes the inbox row (in-app),
  publishes to the recipient's channel (realtime) and sends the email
  (email). All three ride the caller's transaction: the row is part of it, the
  publish goes out at COMMIT and is dropped on ROLLBACK (``Channel.publish``),
  and the email is a message (:func:`hyperdjango.messaging.send_message`) to the
  recipient's VERIFIED email contact method — a delivery row with its
  idempotency key, sent at least once by messaging's queue, its dead letters
  ``hyper messaging dead-letters`` — written in the same transaction; nothing
  is ever sent inline on the request. A recipient with no verified email
  address is not mailed (``hyperdjango_notifications_emails_total{outcome=
  "no_address"}``).
* :func:`unread_count`, :func:`mark_read`, :func:`mark_all_read`,
  :func:`inbox_page`, :func:`preferences_for`, :func:`set_preference` — the
  reads and writes an inbox and a settings page need. The unread count is one
  query that a partial index (``read_at IS NULL``) answers.
* :func:`install_notifications` — says which deliveries this application
  offers (a channel layer for realtime, a durable queue for email) and mounts
  the JSON routes: the inbox, the unread count, marking read, and the
  preferences.

Channel naming is :func:`notification_channel`: ``notifications:{user}`` or
``notifications:{kind}:{tenant}:{user}`` — the tenant, kind and id, is part
of the name, so a socket subscribed inside one organization never hears
another's, nor a plain tenant's that shares its id.

::

    from hyperdjango.audit import EntityRef
    from hyperdjango.notifications import Delivery, NotificationKind, notify, register_kind

    register_kind(NotificationKind("forum.reply", "Replies to your comments"))

    await notify(
        parent.author_id, "forum.reply", actor_id=user.id,
        target=EntityRef("comment", comment.id), message="alice replied",
        data={"post_id": post.id},
    )
"""

import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from hyperdjango.app import HyperApp
from hyperdjango.audit import EntityRef
from hyperdjango.auth.user import User
from hyperdjango.channels import ChannelLayer
from hyperdjango.clock import utc_now
from hyperdjango.conf import get_setting
from hyperdjango.constraints import Check
from hyperdjango.database import get_db
from hyperdjango.enums import StrEnum
from hyperdjango.exceptions import HTTPException
from hyperdjango.expressions import Q
from hyperdjango.extensions import Registry
from hyperdjango.immortal import pin_class
from hyperdjango.immortal_compat import immortal
from hyperdjango.keyset import keyset_page
from hyperdjango.locks import locked_key
from hyperdjango.logging import logger
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Index, Model
from hyperdjango.query import QuerySet
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.retention import Retention
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.tenantref import TenantKind, TenantRef, get_tenant
from hyperdjango.types import JSONValue
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from hyperdjango.write_authority import authority_objects

# Messaging loads the job engine's queue interface; an application that
# offers no email never pays for it.
lazy from hyperdjango.messaging import (
    EMAIL_CHANNEL,
    ContactMethod,
    MessagingNotInstalled,
    messaging_installed,
    send_message,
)
lazy from hyperdjango.native import token_hex

__all__ = [
    "Delivery",
    "Fanout",
    "InboxPage",
    "KindPreference",
    "Notification",
    "NotificationKind",
    "NotificationPreference",
    "NotificationRoutes",
    "NotificationsNotInstalled",
    "PreferenceBody",
    "inbox_page",
    "install_notifications",
    "mark_all_read",
    "mark_read",
    "notification_channel",
    "notification_json",
    "notify",
    "preferences_for",
    "register_kind",
    "registered_kinds",
    "set_preference",
    "unread_count",
]


class Delivery(StrEnum):
    """How a notification reaches its recipient."""

    #: A row in the recipient's inbox.
    IN_APP = "in_app"
    #: A message on the recipient's channel, for an open socket or stream.
    REALTIME = "realtime"
    #: An email to the person's verified email address, a message sent at
    #: least once by hyperdjango.messaging.
    EMAIL = "email"


_KIND_NAME = immortal(re.compile(r"^[a-z][a-z0-9_.]{0,63}\Z"))


@dataclass(frozen=True, slots=True)
class NotificationKind:
    """One kind of notification an application sends.

    ``name`` is what rows and preferences store (``service.event``);
    ``label`` is what a settings page shows; ``defaults`` are the deliveries a
    user who never chose gets.
    """

    name: str
    label: str
    defaults: frozenset[Delivery] = frozenset({Delivery.IN_APP, Delivery.REALTIME})

    def __post_init__(self) -> None:
        if not _KIND_NAME.match(self.name):
            raise ValueError(
                f"NotificationKind name {self.name!r}: a lowercase dotted name "
                "of at most 64 characters (letters, digits, '_', '.')"
            )
        if not self.label:
            raise ValueError(f"NotificationKind {self.name!r} needs a label")


_kinds: Registry[str, NotificationKind] = Registry(
    subject="notification kind", call="register_kind", pin=True
)


def register_kind(kind: NotificationKind, *, replace: bool = False) -> NotificationKind:
    """Declare ``kind``. Declaring the same kind twice is a no-op."""
    return _kinds.register(kind.name, kind, replace=replace)


def registered_kinds() -> list[NotificationKind]:
    """Every declared kind, by name."""
    return [kind for _, kind in sorted(_kinds.snapshot().items())]


def _kind(name: str) -> NotificationKind:
    kind = _kinds.get(name)
    if kind is None:
        raise LookupError(
            f"notification kind {name!r} is not declared; register_kind("
            f"NotificationKind({name!r}, ...)) at import"
        )
    return kind


def notification_channel(user_id: int, tenant: TenantRef | None = None) -> str:
    """The channel a user's realtime notifications are published on: the
    tenant's kind and id are both in the name, so organization 7's channel
    is not plain tenant 7's."""
    if tenant is None:
        return f"notifications:{user_id}"
    return f"notifications:{tenant.kind.value}:{tenant.tenant_id}:{user_id}"


def _retention_window() -> timedelta:
    return timedelta(days=int(get_setting("NOTIFICATION_RETENTION_DAYS")))


def _tenant_pair(name: str) -> Check:
    """A tenant is a kind AND an id or neither (TenantColumns): an
    organization's id and a plain tenant's are different id spaces."""
    return Check(
        name,
        Q(tenant_kind__isnull=True, tenant_id__isnull=True)
        | Q(tenant_kind__isnull=False, tenant_id__isnull=False),
    )


class Notification(TimestampMixin, Model):
    """One thing a user was told. Written by :func:`notify` only."""

    class Meta:
        table = "hyper_notifications"
        write_authority = ("hyperdjango.notifications", "hyperdjango.retention")
        retention = Retention(keep=_retention_window)
        indexes = [
            Index(fields=("recipient_id", "-id"), name="idx_notifications_inbox"),
            # The unread count: every row it counts, and nothing else.
            Index(
                fields=("recipient_id", "tenant_kind", "tenant_id"),
                where="read_at IS NULL",
                name="idx_notifications_unread",
            ),
        ]
        constraints = [_tenant_pair("hyper_notifications_tenant_pair")]

    id: int = Field(primary_key=True, auto=True)
    recipient_id: int = Field(foreign_key=User, on_delete="CASCADE")
    tenant_kind: TenantKind | None = Field(default=None)
    """WHAT the id of the tenant the notification belongs to names; NULL for
    a row outside any tenant, exactly when tenant_id is."""
    tenant_id: int | None = Field(default=None, db_type="BIGINT")
    """The tenant the notification belongs to, in the id space tenant_kind
    names; None outside any tenant (an application with no tenancy)."""
    kind: str = Field(min_length=1, max_length=64)
    # None: nobody acted — the system raised it, or the account is gone.
    actor_id: int | None = Field(default=None, foreign_key=User, on_delete="SET NULL")
    # "" and None: the notification is about no particular thing.
    target_type: str = Field(default="", max_length=64)
    target_id: int | None = Field(default=None)
    message: str = Field(default="", max_length=2000)
    data: dict[str, JSONValue] = Field(default_factory=dict)
    read_at: datetime | None = Field(default=None)

    @property
    def target(self) -> EntityRef | None:
        """What the notification is about, when it is about something."""
        if self.target_id is None:
            return None
        return EntityRef(self.target_type, self.target_id)


class NotificationPreference(TimestampMixin, Model):
    """How one user wants one kind delivered, inside one tenant (or none)."""

    class Meta:
        table = "hyper_notification_preferences"
        indexes = [
            Index(
                fields=("user_id", "kind"),
                unique=True,
                where="tenant_id IS NULL",
                name="uq_notification_prefs_untenanted",
            ),
            Index(
                fields=("user_id", "tenant_kind", "tenant_id", "kind"),
                unique=True,
                where="tenant_id IS NOT NULL",
                name="uq_notification_prefs_tenanted",
            ),
        ]
        constraints = [_tenant_pair("hyper_notification_prefs_tenant_pair")]

    id: int = Field(primary_key=True, auto=True)
    user_id: int = Field(foreign_key=User, on_delete="CASCADE")
    tenant_kind: TenantKind | None = Field(default=None)
    """WHAT the id of the tenant the preference holds in names; NULL for a
    preference outside any tenant, exactly when tenant_id is."""
    tenant_id: int | None = Field(default=None, db_type="BIGINT")
    """The tenant the preference holds in, in the id space tenant_kind names."""
    kind: str = Field(min_length=1, max_length=64)
    in_app: bool = Field(default=True)
    email: bool = Field(default=False)
    realtime: bool = Field(default=True)

    def deliveries(self) -> frozenset[Delivery]:
        chosen: set[Delivery] = set()
        if self.in_app:
            chosen.add(Delivery.IN_APP)
        if self.email:
            chosen.add(Delivery.EMAIL)
        if self.realtime:
            chosen.add(Delivery.REALTIME)
        return frozenset(chosen)


_delivered = _tel_metrics.CounterVec(
    "hyperdjango_notifications_delivered_total",
    "Notification deliveries handed off, by delivery (in_app, realtime, email)",
    ["delivery"],
)
_emails = _tel_metrics.CounterVec(
    "hyperdjango_notifications_emails_total",
    "Notification emails, by outcome: queued (a message to the recipient's "
    "verified email, hyperdjango.messaging), no_address (none verified)",
    ["outcome"],
)
_IN_APP = (Delivery.IN_APP.value,)
_REALTIME = (Delivery.REALTIME.value,)
_EMAIL = (Delivery.EMAIL.value,)


#: Notifications on one page of the mounted inbox route.
INBOX_PAGE_SIZE = 30

#: The longest subject a notification email carries: the first line of the
#: subject (or message), cut here.
EMAIL_SUBJECT_MAX = 200


class NotificationsNotInstalled(RuntimeError):
    """:func:`notify` was called before :func:`install_notifications`."""


@dataclass(frozen=True, slots=True)
class _Installed:
    """What the application offers: the deliveries and their transports."""

    offered: frozenset[Delivery]
    layer: ChannelLayer | None


_installed: _Installed | None = None


def _config() -> _Installed:
    installed = _installed
    if installed is None:
        raise NotificationsNotInstalled(
            "notify() before install_notifications(app): the application has "
            "not said which deliveries it offers"
        )
    return installed


def _scoped_tenant(tenant: TenantRef | None, where: str) -> TenantRef | None:
    """The tenant a write or a preference read belongs to: the active one,
    or ``tenant`` outside every tenant. Naming another tenant (another kind
    with the same id included) inside one is refused."""
    active = get_tenant()
    if active is None:
        return tenant
    if tenant is not None and (tenant.kind, tenant.tenant_id) != (
        active.kind,
        active.tenant_id,
    ):
        raise ValueError(
            f"{where}(tenant={tenant.kind.value}:{tenant.tenant_id}) inside the "
            f"context of tenant {active.kind.value}:{active.tenant_id}: a "
            "notification belongs to the active tenant or to none"
        )
    return active


def _tenant_filter(qs: QuerySet, tenant: TenantRef | None) -> QuerySet:
    """Rows of ``tenant`` exactly (kind AND id), or of no tenant for None."""
    if tenant is None:
        return qs.filter(tenant_id__isnull=True)
    return qs.filter(tenant_kind=tenant.kind, tenant_id=tenant.tenant_id)


def _visible(qs: QuerySet) -> QuerySet:
    """Rows visible from here: the active tenant's (kind AND id), or all
    outside one."""
    tenant = get_tenant()
    if tenant is None:
        return qs
    return qs.filter(tenant_kind=tenant.kind, tenant_id=tenant.tenant_id)


def notification_json(row: Notification) -> dict[str, JSONValue]:
    """A notification as the routes and the realtime push carry it."""
    target: dict[str, JSONValue] | None = None
    if row.target_id is not None:
        target = {"type": row.target_type, "id": row.target_id}
    return {
        "id": row.id,
        "kind": row.kind,
        "message": row.message,
        "actor_id": row.actor_id,
        "target": target,
        "data": row.data,
        "read": row.read_at is not None,
        "read_at": None if row.read_at is None else row.read_at.isoformat(),
        "created_at": row.created_at.isoformat(),
    }


@dataclass(frozen=True, slots=True)
class Fanout:
    """What one :func:`notify` handed off, per delivery."""

    #: The inbox rows written, one per recipient with in-app delivery.
    rows: tuple[Notification, ...] = ()
    #: Recipients published to on their channel (at COMMIT, if in a transaction).
    realtime: tuple[int, ...] = ()
    #: Recipients a message to their verified email was written for.
    email: tuple[int, ...] = ()


async def _chosen(
    user_ids: list[int], tenant: TenantRef | None, kind: str
) -> dict[int, frozenset[Delivery]]:
    rows = await _tenant_filter(
        NotificationPreference.objects.filter(user_id__in=user_ids, kind=kind),
        tenant,
    ).all()
    return {row.user_id: row.deliveries() for row in rows}


def _recipients(recipients: int | Iterable[int], actor_id: int | None) -> list[int]:
    ids = [recipients] if isinstance(recipients, int) else list(recipients)
    seen: dict[int, None] = {}
    for uid in ids:
        if isinstance(uid, bool) or not isinstance(uid, int):
            raise TypeError(
                f"notify() recipients are user ids, got {type(uid).__name__}: {uid!r}"
            )
        if uid != actor_id:
            seen[uid] = None
    return list(seen)


async def notify(
    recipients: int | Iterable[int],
    kind: str,
    *,
    actor_id: int | None = None,
    target: EntityRef | None = None,
    message: str = "",
    data: dict[str, JSONValue] | None = None,
    subject: str = "",
    body: str = "",
    tenant: TenantRef | None = None,
) -> Fanout:
    """Tell ``recipients`` about something, each by the deliveries they chose.

    The actor is never told about their own action. Each recipient's
    deliveries are their preference for ``kind`` in this tenant, else the
    kind's defaults, narrowed to what the application offers. The inbox row
    is written in the caller's transaction; the realtime publish goes out at
    its COMMIT (dropped on ROLLBACK); the email is a message
    (:func:`hyperdjango.messaging.send_message`, purpose ``kind``) to the
    recipient's verified email contact method, its delivery row written in
    the same transaction, with ``subject`` (default: the message; its first
    line) and ``body`` (default: the message). ``tenant`` defaults to the
    active tenant; outside every tenant an operator may name one.
    """
    declared = _kind(kind)
    installed = _config()
    tenant = _scoped_tenant(tenant, "notify")
    ids = _recipients(recipients, actor_id)
    if not ids:
        return Fanout()
    chosen = await _chosen(ids, tenant, kind)
    payload_data = {} if data is None else data
    wanting_email = [
        uid
        for uid in ids
        if Delivery.EMAIL in chosen.get(uid, declared.defaults) & installed.offered
    ]
    addresses = await _verified_email(wanting_email) if wanting_email else {}
    # One fan-out, one key per recipient: the delivery is the message's unit
    # of at-least-once (its job retries resend it, never a second delivery).
    fanout_key = token_hex(16) if addresses else ""
    rows: list[Notification] = []
    pushed: list[int] = []
    mailed: list[int] = []
    db = get_db()
    for uid in ids:
        deliveries = chosen.get(uid, declared.defaults) & installed.offered
        row = Notification(
            recipient_id=uid,
            tenant_kind=None if tenant is None else tenant.kind,
            tenant_id=None if tenant is None else tenant.tenant_id,
            kind=kind,
            actor_id=actor_id,
            target_type="" if target is None else target.type,
            target_id=None if target is None else target.int_id,
            message=message,
            data=payload_data,
        )
        if Delivery.IN_APP in deliveries:
            await row.save()
            rows.append(row)
            _delivered.inc_tuple(_IN_APP)
        else:
            # Not kept in the inbox: the push still says when it happened.
            row.created_at = utc_now()
        if Delivery.REALTIME in deliveries and installed.layer is not None:
            channel = installed.layer.channel(notification_channel(uid, tenant))
            await channel.publish(
                {"type": "notification", "notification": notification_json(row)}
            )
            pushed.append(uid)
            _delivered.inc_tuple(_REALTIME)
        if Delivery.EMAIL not in deliveries:
            continue
        contact = addresses.get(uid)
        if contact is None:
            _emails.inc_tuple(("no_address",))
            continue
        heading = subject or message
        await send_message(
            contact,
            purpose=kind,
            subject=heading.splitlines()[0][:EMAIL_SUBJECT_MAX] if heading else "",
            body=body or message,
            idempotency_key=f"notification:{fanout_key}:{uid}",
            db=db,
        )
        mailed.append(uid)
        _emails.inc_tuple(("queued",))
        _delivered.inc_tuple(_EMAIL)
    return Fanout(rows=tuple(rows), realtime=tuple(pushed), email=tuple(mailed))


async def _verified_email(user_ids: list[int]) -> dict[int, ContactMethod]:
    """Each active account's verified email contact method (its first, by
    id), for those that have one: where a notification email goes. An
    account's unverified ``User.email`` is never mailed."""
    active: list[int] = (
        await User.objects.filter(id__in=user_ids, is_active=True)
        .values_list("id", flat=True)
        .all()
    )
    found: dict[int, ContactMethod] = {}
    for contact in (
        await ContactMethod.objects.filter(
            user_id__in=sorted(active),
            channel=EMAIL_CHANNEL,
            verified_at__isnull=False,
        )
        .order_by("id")
        .all()
    ):
        found.setdefault(contact.user_id, contact)
    return found


# ── Reads and read state ────────────────────────────────────────────────────

_writes = authority_objects(Notification, sys.modules[__name__])


def inbox(user_id: int) -> QuerySet:
    """``user_id``'s notifications visible from here (the active tenant's)."""
    return _visible(Notification.objects.filter(recipient_id=user_id))


async def unread_count(user_id: int) -> int:
    """How many of ``user_id``'s notifications are unread — one indexed count."""
    return await _visible(
        Notification.objects.filter(recipient_id=user_id, read_at__isnull=True)
    ).count()


async def mark_read(user_id: int, notification_id: int) -> bool:
    """Mark one of ``user_id``'s notifications read. False: not theirs, or read."""
    changed = await _visible(
        _writes.filter(id=notification_id, recipient_id=user_id, read_at__isnull=True)
    ).update(read_at=utc_now())
    return changed == 1


async def mark_all_read(user_id: int) -> int:
    """Mark every unread notification of ``user_id`` read; returns how many."""
    return await _visible(
        _writes.filter(recipient_id=user_id, read_at__isnull=True)
    ).update(read_at=utc_now())


@dataclass(frozen=True, slots=True)
class InboxPage:
    """One page of an inbox, newest first."""

    items: list[Notification]
    next_cursor: str | None


async def inbox_page(
    user_id: int, *, cursor: str | None = None, limit: int = 30
) -> InboxPage:
    """A keyset page of ``user_id``'s inbox, newest first."""
    page = await keyset_page(
        inbox(user_id),
        ordering="-id",
        cursor=cursor,
        limit=limit,
        scope=f"user:{user_id}",
    )
    # bounded: one keyset page, the limit capped by REQUEST_MAX_LIMIT
    return InboxPage(items=list(page.items), next_cursor=page.next_cursor)


# ── Preferences ─────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class KindPreference:
    """One kind as a user receives it: the chosen deliveries and the offer."""

    kind: str
    label: str
    in_app: bool
    email: bool
    realtime: bool
    #: Whether the user chose, or these are the kind's defaults.
    chosen: bool

    def as_json(self, offered: frozenset[Delivery]) -> dict[str, JSONValue]:
        return {
            "kind": self.kind,
            "label": self.label,
            "in_app": self.in_app,
            "email": self.email,
            "realtime": self.realtime,
            "chosen": self.chosen,
            "offered": sorted(d.value for d in offered),
        }


def _preference(
    kind: NotificationKind, deliveries: frozenset[Delivery], chosen: bool
) -> KindPreference:
    return KindPreference(
        kind=kind.name,
        label=kind.label,
        in_app=Delivery.IN_APP in deliveries,
        email=Delivery.EMAIL in deliveries,
        realtime=Delivery.REALTIME in deliveries,
        chosen=chosen,
    )


async def preferences_for(user_id: int) -> list[KindPreference]:
    """How ``user_id`` receives every declared kind, here (the active tenant)."""
    tenant = _scoped_tenant(None, "preferences_for")
    rows = await _tenant_filter(
        NotificationPreference.objects.filter(user_id=user_id), tenant
    ).all()
    # bounded: at most one row per declared kind (unique per user, tenant
    # and kind), and kinds are declared at import, never from a request
    by_kind = {row.kind: row for row in rows}
    result: list[KindPreference] = []
    for kind in registered_kinds():
        row = by_kind.get(kind.name)
        if row is None:
            result.append(_preference(kind, kind.defaults, False))
        else:
            result.append(_preference(kind, row.deliveries(), True))
    return result


async def set_preference(
    user_id: int, kind: str, *, in_app: bool, email: bool, realtime: bool
) -> KindPreference:
    """Record how ``user_id`` wants ``kind`` delivered, here (the active tenant).

    A delivery the application does not offer cannot be turned on: the
    refusal names it (``ValueError``) rather than storing a choice nothing
    would ever act on.
    """
    declared = _kind(kind)
    wanted: set[Delivery] = set()
    if in_app:
        wanted.add(Delivery.IN_APP)
    if email:
        wanted.add(Delivery.EMAIL)
    if realtime:
        wanted.add(Delivery.REALTIME)
    unavailable = sorted(d.value for d in wanted - _config().offered)
    if unavailable:
        raise ValueError(
            f"this application does not deliver notifications by {', '.join(unavailable)}"
        )
    tenant = _scoped_tenant(None, "set_preference")
    db = get_db()
    async with db.transaction():
        await locked_key(
            db,
            "notifications.preference",
            user_id,
            "" if tenant is None else tenant.kind.value,
            0 if tenant is None else tenant.tenant_id,
            kind,
        )
        row = await _tenant_filter(
            NotificationPreference.objects.filter(user_id=user_id, kind=kind),
            tenant,
        ).first()
        if row is None:
            row = NotificationPreference(
                user_id=user_id,
                tenant_kind=None if tenant is None else tenant.kind,
                tenant_id=None if tenant is None else tenant.tenant_id,
                kind=kind,
            )
        row.in_app = in_app
        row.email = email
        row.realtime = realtime
        await row.save()
    return _preference(declared, row.deliveries(), True)


# ── Installation and routes ─────────────────────────────────────────────────


class PreferenceBody(BaseModel):
    """A preference change: the kind and each delivery on or off."""

    kind: str = VField(min_length=1, max_length=64)
    in_app: bool = VField(default=True)
    email: bool = VField(default=False)
    realtime: bool = VField(default=True)


@dataclass(frozen=True, slots=True)
class NotificationRoutes:
    """The paths :func:`install_notifications` mounted."""

    inbox: str
    unread: str
    read_all: str
    read_one: str
    preferences: str


def _signed_in(request: Request) -> int:
    user = request.user
    if user is None or not user.is_authenticated or user.id is None:
        raise HTTPException(401, "Authentication required")
    return user.id


def install_notifications(
    app: HyperApp,
    *,
    layer: ChannelLayer | None = None,
    email: bool = False,
    prefix: str = "/notifications",
    routes: bool = True,
) -> NotificationRoutes | None:
    """Say which deliveries ``app`` offers, and mount the notification routes.

    In-app is always offered. ``layer`` offers realtime (published on
    :func:`notification_channel`); ``email=True`` offers email, sent as a
    message through :mod:`hyperdjango.messaging` -- which must be installed
    first (``install_messaging(queue)``: refused by name otherwise), since
    its queue, delivery rows and dead letters are the email's.

    Mounted under ``prefix`` for the signed-in user (401 otherwise), in JSON:
    ``GET {prefix}`` the inbox (``?cursor=``), ``GET {prefix}/unread`` the
    count, ``POST {prefix}/{id}/read`` one read (404 when it is not theirs or
    already read), ``POST {prefix}/read`` all read, ``GET {prefix}/preferences``
    every kind as they receive it, ``POST {prefix}/preferences`` a
    :class:`PreferenceBody` (400 for an undeclared kind or a delivery not
    offered).
    """
    global _installed
    offered: set[Delivery] = {Delivery.IN_APP}
    if layer is not None:
        offered.add(Delivery.REALTIME)
    if email:
        if not messaging_installed():
            raise MessagingNotInstalled(
                "install_notifications(email=True) before install_messaging(queue): "
                "a notification email is a message (hyperdjango.messaging), sent on "
                "messaging's queue -- install messaging first"
            )
        offered.add(Delivery.EMAIL)
    installed = _Installed(offered=frozenset(offered), layer=layer)
    _installed = installed
    logger.info(
        "notifications: offering {offered}",
        offered=sorted(d.value for d in installed.offered),
    )
    if not routes:
        return None
    mounted = NotificationRoutes(
        inbox=prefix,
        unread=f"{prefix}/unread",
        read_all=f"{prefix}/read",
        read_one=f"{prefix}/{{notification_id:int}}/read",
        preferences=f"{prefix}/preferences",
    )

    async def inbox_route(request: Request) -> Response:
        uid = _signed_in(request)
        page = await inbox_page(
            uid, cursor=request.GET.get("cursor") or None, limit=INBOX_PAGE_SIZE
        )
        return Response.json(
            {
                # bounded: one keyset page, INBOX_PAGE_SIZE rows capped by
                # REQUEST_MAX_LIMIT
                "results": [notification_json(n) for n in page.items],
                "next_cursor": page.next_cursor,
                "unread": await unread_count(uid),
            }
        )

    async def unread_route(request: Request) -> Response:
        return Response.json({"unread": await unread_count(_signed_in(request))})

    async def read_all_route(request: Request) -> Response:
        return Response.json({"marked": await mark_all_read(_signed_in(request))})

    async def read_one_route(request: Request, notification_id: int) -> Response:
        if not await mark_read(_signed_in(request), notification_id):
            raise HTTPException(404, "No such unread notification")
        return Response.json({"id": notification_id, "read": True})

    async def preferences_route(request: Request) -> Response:
        uid = _signed_in(request)
        return Response.json(
            {
                # bounded: one entry per declared kind, a registry the
                # application fills at import, never from a request
                "preferences": [
                    p.as_json(installed.offered) for p in await preferences_for(uid)
                ]
            }
        )

    async def set_preference_route(request: Request, body: PreferenceBody) -> Response:
        uid = _signed_in(request)
        try:
            chosen = await set_preference(
                uid,
                body.kind,
                in_app=body.in_app,
                email=body.email,
                realtime=body.realtime,
            )
        except LookupError:
            return Response.error(
                400,
                f"Unknown notification kind {body.kind!r}",
                errors={"kind": ["not a notification kind"]},
            )
        except ValueError as exc:
            return Response.error(400, str(exc))
        return Response.json(chosen.as_json(installed.offered))

    app.get(mounted.inbox)(inbox_route)
    app.get(mounted.unread)(unread_route)
    app.post(mounted.read_all)(read_all_route)
    app.post(mounted.read_one)(read_one_route)
    app.get(mounted.preferences)(preferences_route)
    app.post(mounted.preferences)(set_preference_route)
    return mounted


pin_class(NotificationKind)
pin_class(Fanout)
pin_class(KindPreference)
