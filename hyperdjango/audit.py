"""Activity events: the platform's one record of who did what to which thing.

Services kept their own trails of the same shape — an organization's audit
log of creates and deletes, a ticket's activity timeline, a moderation log —
each with its own table, its own writer, its own idea of who the actor is (a
session user, the member who minted an API key, the system) and, twice, the
detail as JSON text written with ``json.dumps`` or an f-string. One of those
f-strings let a filename's quote reshape the document. The framework kept two
more: the admin's change log and the RBAC trail of authorization changes.
They are this record now too.

:class:`ActivityEvent` is that record once, in ``hyper_activity_events``:

* **actor** — ``actor_id``, a foreign key to ``hyper_users`` (``SET NULL``:
  the trail outlives the account), ``actor_username``, the name the actor
  went by WHEN it acted (a snapshot: the account may be renamed or deleted
  later; a system or service actor's label, ``system:billing``, when no
  account acted), ``via`` — how the actor was established (session, API key,
  service, system, CLI) — and ``actor_role``, the capacity it acted in when
  the application distinguishes one (``"agent"``, ``"customer"``);
* **verb** — what happened, a short machine name (``"create"``,
  ``"status_changed"``, ``"grant_role"``, the admin's ``"change"``);
* **target** — ``target_type`` + ``target_id``, the kind of thing and its
  key, spelled canonically by :class:`EntityRef` (below);
* **outcome** — ok, denied or failed;
* **detail** — a JSONB document (a ``dict``), so a value from a request is
  data inside it and never text spliced into its syntax (the admin's field
  diff is ``detail["changes"]``, ``{field: {"old": ..., "new": ...}}``);
* **scope** — ``tenant_kind`` + ``tenant_id``, the active tenant's by
  default and both ``None`` for a row outside any tenant (an application
  with no tenancy, a platform operator's action, a site-wide authorization
  change) — which is why the table is not a ``TenantMixin`` model, whose
  rows always name one. The kind is stored beside the id (NULL together, by
  CHECK) because an organization's id and a plain tenant's are different id
  spaces. Reads go through :func:`activity`, which scopes to the active
  tenant by kind AND id, and the request's id and client IP are kept when a
  request is given.

The target key. ``target_id`` is TEXT so one column holds every key shape a
target has — an integer id, a text key, a composite primary key. Each key has
exactly one spelling, :attr:`EntityRef.key`:

* an ``int`` is its decimal digits (``42``, ``-7``);
* a ``str`` is itself when it reads as nothing else — it is not empty, does
  not start with ``[`` or ``"``, is not an integer's decimal spelling, and
  holds no control character or lone surrogate; otherwise it is its JSON
  string (``"42"`` with the quotes, RFC 8785 escaping), so the text key
  ``"42"`` and the integer ``42`` are different targets;
* a composite key (a ``tuple`` of two or more ``int``/``str`` parts) is the
  RFC 8785 (``hyperdjango.canonical.jcs``) JSON array of its parts
  (``["post",17]``).

The three forms cannot be mistaken for one another (a composite starts with
``[``, a quoted text key with ``"``, a plain one with neither and is not a
decimal), so :meth:`EntityRef.from_key` reads every key back as the value it
was written from. A key with no such spelling is refused by name: an empty
text key, a ``bool``, a float, a one-part tuple (spell it as its part), an
integer part past ±(2⁵³−1) inside a composite, a key longer than
:data:`ENTITY_KEY_MAX` characters.

:func:`record_activity` is the one writer, and :func:`record_activities` its
set form (``Meta.write_authority``: the generic writers — admin forms, REST
viewsets, fixtures, set-based ORM verbs — refuse the table). Both join the
caller's open transaction (``db=`` names the handle when the caller holds
one), so an event about a write that rolls back rolls back with it.
:func:`actor_of` is how a request names its actor: an API-key request acts as
the member who minted the key (``via=api_key``), a signed-in session as its
user, anything else as nobody.

::

    from hyperdjango.audit import EntityRef, record_activity, activity_for

    await record_activity(
        "state_changed", EntityRef("ticket", ticket.id), request=request,
        actor_role="agent", detail={"old_state_id": 1, "new_state_id": 4},
    )
    timeline = await activity_for(EntityRef("ticket", ticket.id), limit=50)
"""

import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from types import EllipsisType

from hyperdjango.canonical import jcs
from hyperdjango.constraints import Check
from hyperdjango.database import Database
from hyperdjango.enums import StrEnum
from hyperdjango.expressions import Q
from hyperdjango.immortal import immortal, object_setattr, pin_class
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Index, Model
from hyperdjango.native import fast_json_loads
from hyperdjango.query import QuerySet
from hyperdjango.request import Request
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.tenantref import TenantKey, TenantKind, get_tenant
from hyperdjango.types import JSONValue
from hyperdjango.write_authority import authority_objects

# Lazy: the RBAC tables are provisioned with this one (RBAC_MODELS), so
# hyperdjango.auth.user imports this module; the account model and the
# principal's ``via`` are needed only when an actor is resolved.
lazy from hyperdjango.auth.user import PrincipalVia, User

__all__ = [
    "ENTITY_KEY_MAX",
    "ActivityEvent",
    "ActivityRecord",
    "Actor",
    "ActorVia",
    "CLI_ACTOR",
    "EntityKey",
    "EntityRef",
    "Outcome",
    "SYSTEM_ACTOR",
    "activity",
    "activity_by",
    "activity_for",
    "actor_of",
    "record_activities",
    "record_activity",
]

_THIS = sys.modules[__name__]

#: The longest spelled key a target may have (``target_id``'s bound).
ENTITY_KEY_MAX = 512

#: A key's value: an integer id, a text key, or a composite key's parts.
type EntityKey = int | str | tuple[int | str, ...]

#: An integer's one decimal spelling: no sign but ``-``, no leading zero.
_DECIMAL = immortal(re.compile(r"-?(?:0|[1-9][0-9]*)\Z"))
#: What a text key cannot carry plainly: a C0 control, DEL, a lone surrogate.
_UNPLAIN = immortal(re.compile(r"[\x00-\x1f\x7f\ud800-\udfff]"))


class ActorVia(StrEnum):
    """How the actor of an event was established."""

    SESSION = "session"
    API_KEY = "api_key"
    SERVICE = "service"
    #: The account a one-time link was minted for, acting by that link
    #: (``hyperdjango.onetime``) — no session, no key.
    LINK = "link"
    #: The account whose VERIFIED contact method sent a reply through a
    #: message channel, as the channel's provider verified it
    #: (``hyperdjango.messaging`` inbound) — no session, no key.
    CHANNEL = "channel"
    #: No account acted: a scheduled job, a signal, an automated rule.
    SYSTEM = "system"
    #: The named account, acting by an operator's command (``hyper …``) run
    #: on a host of the deployment — no session, no key.
    CLI = "cli"


class Outcome(StrEnum):
    """How the attempt the event records ended."""

    OK = "ok"
    DENIED = "denied"
    FAILED = "failed"


def _spell_text_key(text: str) -> str:
    if not text:
        raise ValueError("an entity's text key names something; got ''")
    if text[0] in '["' or _DECIMAL.match(text) or _UNPLAIN.search(text):
        # NotCanonical (a ValueError) for a lone surrogate.
        return jcs(text).decode()
    return text


def _spell_key(kind: str, key: EntityKey) -> str:
    """``key``'s one spelling (see the module docstring), or refused."""
    match key:
        case bool():
            raise TypeError(f"EntityRef({kind!r}) key is not a bool, got {key!r}")
        case int():
            spelled = str(key)
        case str():
            spelled = _spell_text_key(key)
        case tuple():
            if len(key) < 2:
                raise ValueError(
                    f"EntityRef({kind!r}): a composite key has two or more parts, "
                    f"got {key!r}; a one-part key is spelled as its part"
                )
            for part in key:
                if type(part) is not int and type(part) is not str:
                    raise TypeError(
                        f"EntityRef({kind!r}): a composite key's parts are int or "
                        f"str, got {type(part).__name__}: {part!r}"
                    )
            # NotCanonical (a ValueError) for an integer part past ±(2**53-1).
            spelled = jcs(list(key)).decode()
        case _:
            raise TypeError(
                f"EntityRef({kind!r}) key is an int, a str or a tuple of them, "
                f"got {type(key).__name__}: {key!r}"
            )
    if len(spelled) > ENTITY_KEY_MAX:
        raise ValueError(
            f"EntityRef({kind!r}) key spells to {len(spelled)} characters, past "
            f"ENTITY_KEY_MAX ({ENTITY_KEY_MAX})"
        )
    return spelled


@dataclass(frozen=True, slots=True)
class EntityRef:
    """The thing an event is about: its kind and its key.

    ``id`` is the key as the caller holds it (an ``int``, a ``str``, or a
    composite key's parts as a ``tuple``); ``key`` is its one canonical
    spelling, what ``target_id`` stores (the module docstring gives the
    rule). A key with no spelling is refused here, by name.
    """

    type: str
    id: EntityKey
    key: str = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self.type:
            raise ValueError("EntityRef.type names the kind of thing; got ''")
        object_setattr(self, "key", _spell_key(self.type, self.id))

    @property
    def int_id(self) -> int:
        """The key as an integer, for a store keyed by integer ids (deadlines,
        outbound calls, webhooks, notifications); refused by name otherwise."""
        key = self.id
        if type(key) is not int:
            raise TypeError(
                f"{self.type} {self.key} has no integer key; this store keys "
                f"its subjects by integer id"
            )
        return key

    @classmethod
    def from_key(cls, kind: str, key: str) -> EntityRef:
        """The reference ``key`` (a stored ``target_id``) spells — the value it
        was written from; a text that is no key's canonical spelling is
        refused."""
        value: EntityKey
        if key.startswith("["):
            parts = fast_json_loads(key)
            if not isinstance(parts, list):
                raise ValueError(f"{kind} key {key!r} is not a composite key")
            value = tuple(parts)
        elif key.startswith('"'):
            text = fast_json_loads(key)
            if not isinstance(text, str):
                raise ValueError(f"{kind} key {key!r} is not a text key")
            value = text
        elif _DECIMAL.match(key):
            value = int(key)
        else:
            value = key
        ref = cls(kind, value)
        if ref.key != key:
            raise ValueError(
                f"{kind} key {key!r} is not canonical; its value spells {ref.key!r}"
            )
        return ref


@dataclass(frozen=True, slots=True)
class Actor:
    """Who acted: an account (or nobody), how it was established, and the
    name it acted under.

    ``username`` is the snapshot an event keeps: the account's username, or a
    label for an actor that is no account (``system:billing``). Left empty
    for an account, :func:`record_activity` reads the account's current
    username. It is not part of the actor's identity (equality is ``id`` and
    ``via``).
    """

    id: int | None
    via: ActorVia
    username: str = field(default="", compare=False)


#: Nobody acted: what a request with no signed-in user or key resolves to.
SYSTEM_ACTOR = Actor(id=None, via=ActorVia.SYSTEM)
#: An operator at a `hyper …` command: the host login is not a platform
#: account, so no account is named -- the act is the CLI's.
CLI_ACTOR = Actor(id=None, via=ActorVia.CLI)


class ActivityEvent(TimestampMixin, Model):
    """One recorded event. Appended by :func:`record_activity` only."""

    class Meta:
        table = "hyper_activity_events"
        write_authority = ("hyperdjango.audit", "hyperdjango.retention")
        indexes = [
            Index(
                fields=("target_type", "target_id", "-created_at"),
                name="idx_activity_target",
            ),
            Index(fields=("actor_id", "-created_at"), name="idx_activity_actor"),
            # One tenant's trail, newest first, a keyset page (by id) at a
            # time: every read orders by id.
            Index(
                fields=("tenant_kind", "tenant_id", "-id"),
                name="idx_activity_tenant",
            ),
            # How often one tenant did one thing lately — the window a
            # per-organization send limit counts over.
            Index(
                fields=("tenant_kind", "tenant_id", "verb", "created_at"),
                name="idx_activity_tenant_verb",
            ),
        ]
        constraints = [
            # A tenant is a kind AND an id or neither (TenantColumns).
            Check(
                "hyper_activity_events_tenant_pair",
                Q(tenant_kind__isnull=True, tenant_id__isnull=True)
                | Q(tenant_kind__isnull=False, tenant_id__isnull=False),
            ),
        ]

    id: int = Field(primary_key=True, auto=True)
    tenant_kind: TenantKind | None = Field(default=None)
    """WHAT the id of the tenant the event was recorded in names; NULL for a
    row outside any tenant, exactly when tenant_id is."""
    tenant_id: int | None = Field(default=None, db_type="BIGINT")
    """The tenant the event was recorded in, in the id space tenant_kind
    names; None outside any tenant (an application with no tenancy, or an
    operator action across tenants)."""
    actor_id: int | None = Field(
        default=None, foreign_key="hyper_users", on_delete="SET NULL"
    )
    actor_username: str = Field(default="")
    """The name the actor acted under, as it was at the event (a snapshot);
    "" when nobody acted."""
    via: ActorVia = Field(default=ActorVia.SYSTEM)
    actor_role: str = Field(default="", max_length=64)
    verb: str = Field(min_length=1, max_length=64)
    target_type: str = Field(min_length=1, max_length=64)
    target_id: str = Field(min_length=1, max_length=ENTITY_KEY_MAX)
    """The target's key in its canonical spelling (:attr:`EntityRef.key`)."""
    outcome: Outcome = Field(default=Outcome.OK)
    detail: dict[str, JSONValue] = Field(default_factory=dict)
    request_id: str = Field(default="", max_length=128)
    client_ip: str = Field(default="", max_length=64)

    @property
    def target(self) -> EntityRef:
        """The target as a reference, its key read back as written."""
        return EntityRef.from_key(self.target_type, self.target_id)


@dataclass(frozen=True, slots=True)
class ActivityRecord:
    """One event of a set :func:`record_activities` writes together.

    ``tenant`` is :func:`record_activity`'s: ``...`` the active tenant (or
    none outside one), ``None`` outside every tenant, a key that tenant.
    """

    verb: str
    target: EntityRef
    detail: dict[str, JSONValue] | None = None
    tenant: TenantKey | None | EllipsisType = ...
    outcome: Outcome = Outcome.OK


_activity_events = _tel_metrics.CounterVec(
    "hyperdjango_activity_events_total",
    "Activity events recorded, by outcome",
    ["outcome"],
)


def actor_of(request: Request) -> Actor:
    """The account ``request`` acts as, and how it was established.

    An API-key request acts as the member who minted the key; a key the
    organization itself holds (a service account, a resource key —
    ``PrincipalVia.SERVICE``) as the organization's service; a signed-in
    session as its user; anything else as nobody.
    """
    principal = request.api_principal
    if principal is not None:
        # A key the organization holds (a service account, a resource key) is
        # not a member's: it acts as the organization's service, as nobody.
        if principal.via is PrincipalVia.SERVICE:
            return Actor(id=None, via=ActorVia.SERVICE, username=principal.username)
        return Actor(id=principal.user_id, via=ActorVia.API_KEY)
    user = request.user
    if user is not None and user.is_authenticated:
        return Actor(id=user.id, via=ActorVia.SESSION, username=user.username)
    return SYSTEM_ACTOR


async def _snapshot(actor: Actor, db: Database | None) -> str:
    """The username an event records for ``actor``: the one it carries, else
    the account's current one. An id naming no account is refused here,
    before an INSERT whose foreign key would fail (and, inside the caller's
    transaction, poison it)."""
    if actor.username or actor.id is None:
        return actor.username
    qs = User.objects if db is None else User.objects.using(db)
    name = await qs.filter(id=actor.id).values_list("username", flat=True).first()
    if name is None:
        raise ValueError(
            f"activity actor {actor.id} names no account in hyper_users; an "
            "event's actor is an account or nobody"
        )
    return name


def _scope(tenant: TenantKey | None | EllipsisType) -> TenantKey | None:
    """The tenant an event is recorded in: the active one by default, none
    outside every tenant, or the one named — which, inside a tenant, must
    be that tenant (an event cannot be filed in another tenant's trail)."""
    active = get_tenant()
    if tenant is ...:
        return None if active is None else TenantKey(active.kind, active.tenant_id)
    if tenant is None or active is None:
        return tenant
    if (tenant.kind, tenant.tenant_id) != (active.kind, active.tenant_id):
        raise ValueError(
            f"record_activity(tenant={tenant.kind.value}:{tenant.tenant_id}) "
            f"inside the context of tenant {active.kind.value}:"
            f"{active.tenant_id}: an event is recorded in the active tenant "
            "or outside every tenant"
        )
    return tenant


def _event(
    record: ActivityRecord,
    actor: Actor,
    username: str,
    actor_role: str,
    request: Request | None,
) -> ActivityEvent:
    scope = _scope(record.tenant)
    return ActivityEvent(
        tenant_kind=None if scope is None else scope.kind,
        tenant_id=None if scope is None else scope.tenant_id,
        actor_id=actor.id,
        actor_username=username,
        via=actor.via,
        actor_role=actor_role,
        verb=record.verb,
        target_type=record.target.type,
        target_id=record.target.key,
        outcome=record.outcome,
        detail={} if record.detail is None else record.detail,
        request_id=(request.request_id or "") if request is not None else "",
        client_ip=request.client_ip if request is not None else "",
    )


async def record_activity(
    verb: str,
    target: EntityRef,
    *,
    request: Request | None = None,
    actor: Actor | None = None,
    actor_role: str = "",
    outcome: Outcome = Outcome.OK,
    detail: dict[str, JSONValue] | None = None,
    tenant: TenantKey | None | EllipsisType = ...,
    db: Database | None = None,
) -> ActivityEvent:
    """Append one event and return it.

    The actor is ``actor`` when given, else the request's (:func:`actor_of`),
    else nobody; its username is snapshotted onto the row. ``tenant`` left
    out is the active tenant, or none outside any; ``None`` records the event
    outside every tenant; a key names the tenant, which inside a tenant must
    be the active one. With a request, its id and client IP are kept too.
    Written through ``db`` when given, else the caller's open transaction, if
    any.
    """
    if actor is None:
        actor = actor_of(request) if request is not None else SYSTEM_ACTOR
    record = ActivityRecord(verb, target, detail, tenant, outcome)
    event = _event(record, actor, await _snapshot(actor, db), actor_role, request)
    await event.save(db=db)
    _activity_events.inc_tuple((outcome.value,))
    return event


async def record_activities(
    records: Sequence[ActivityRecord],
    *,
    request: Request | None = None,
    actor: Actor | None = None,
    actor_role: str = "",
    db: Database | None = None,
) -> int:
    """Append several events by one actor in ONE statement; returns how many.

    What a set-based verb writes: the rows its one-at-a-time form writes
    through :func:`record_activity`, inserted together, all or none.
    """
    if not records:
        return 0
    if actor is None:
        actor = actor_of(request) if request is not None else SYSTEM_ACTOR
    username = await _snapshot(actor, db)
    events = [_event(r, actor, username, actor_role, request) for r in records]
    qs = authority_objects(ActivityEvent, _THIS)
    await (qs if db is None else qs.using(db)).bulk_create(events)
    for record in records:
        _activity_events.inc_tuple((record.outcome.value,))
    return len(events)


def activity() -> QuerySet:
    """Events visible from here: the active tenant's, or every row outside one.

    Every read of the trail goes through this (the verbs below do), so a view
    paginating an organization's trail cannot forget the tenant it is in.
    Matched by kind AND id: a plain tenant sharing an organization's id
    reads none of its events.
    """
    tenant = get_tenant()
    if tenant is None:
        # The manager IS the unfiltered queryset (``.all()`` would run it).
        return ActivityEvent.objects
    return ActivityEvent.objects.filter(
        tenant_kind=tenant.kind, tenant_id=tenant.tenant_id
    )


async def activity_for(target: EntityRef, *, limit: int = 50) -> list[ActivityEvent]:
    """The newest ``limit`` events about ``target``, newest first."""
    return (
        await activity()
        .filter(target_type=target.type, target_id=target.key)
        .order_by("-id")
        .limit(limit)
        .all()
    )


async def activity_by(actor_id: int, *, limit: int = 50) -> list[ActivityEvent]:
    """The newest ``limit`` events ``actor_id`` took, newest first."""
    return await activity().filter(actor_id=actor_id).order_by("-id").limit(limit).all()


pin_class(EntityRef)
pin_class(Actor)
pin_class(ActivityRecord)
