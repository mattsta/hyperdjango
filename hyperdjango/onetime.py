"""One-time links: a signed, expiring, single-use credential for one action.

A page carries "acknowledge" and "resolve" links that work from a phone with
no session; an email carries a "confirm" link. Each must work once, for the
person it was sent to, for the action it names, before it expires — and a
replayed or forged one must do nothing. The platform's invitation already
had the mechanics; this module is them once, for any purpose:

* :func:`register_link_purpose` declares a purpose (``pager.incident``), the
  actions its links may carry, and how long they live. Its signing engine is
  derived once, at the purpose's first link, from the deployment's session
  secrets for that purpose
  (``hyperdjango.signing.TokenEngineSpec.derived``), so a key rotation is a
  setting and no two purposes' links verify alike.
* :func:`mint` writes a :class:`OneTimeLink` row — the SHA-256 of a 256-bit
  random reference (the raw value is never stored), the subject, the user it
  acts for, the action, ``expires_at`` and the tenant (its four columns,
  :class:`hyperdjango.tenancy.TenantColumns`: an organization's id and a
  plain tenant's are different id spaces, so the kind is kept with the id)
  — and returns the signed reference: the token that goes in the URL.
  :attr:`Link.tenant` gives the holder that tenant back as a reference.
* :func:`peek` reads a live link without spending it (the page a link opens
  shows what it will do); :func:`consume` spends it with one conditional
  UPDATE (``consumed_at`` unset and not yet expired), so two clicks — or two
  servers — never both act. A token that does not verify is refused before
  any read; otherwise the refusal says why: unknown, expired, used
  (:class:`LinkRefused`).

Expiry is judged by the platform clock (``at``, default
``hyperdjango.clock.utc_now``) against the row — never by a token TTL. Rows
are deleted by the retention sweep :data:`KEEP_EXPIRED` after they expired.
"""

import sys
from dataclasses import dataclass
from datetime import datetime, timedelta

from hyperdjango.audit import EntityRef
from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.constraints import Check
from hyperdjango.database import Database
from hyperdjango.enums import Enum
from hyperdjango.expressions import Q
from hyperdjango.extensions import Registry
from hyperdjango.immortal import pin_class
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import DatabaseDefault, Field, Model
from hyperdjango.native._crypto import sha256_hex, token_urlsafe
from hyperdjango.retention import Retention
from hyperdjango.signing import SESSION_SECRETS, TokenEngineSpec
from hyperdjango.tenancy import TenantColumns, TenantKind, TenantRef, get_tenant
from hyperdjango.write_authority import authority_objects

__all__ = [
    "KEEP_EXPIRED",
    "Link",
    "LinkPurpose",
    "LinkRefusal",
    "LinkRefused",
    "OneTimeLink",
    "consume",
    "mint",
    "peek",
    "register_link_purpose",
]

_THIS = sys.modules[__name__]

PURPOSE_MAX = 64
ACTION_MAX = 32
SUBJECT_TYPE_MAX = 64
TOKEN_MAX = 512
KEEP_EXPIRED = timedelta(days=30)


class OneTimeLink(TimestampMixin, Model):
    """One link: what it does, for whom, until when — and whether it did."""

    class Meta:
        table = "hyper_onetime_links"
        write_authority = ("hyperdjango.onetime", "hyperdjango.retention")
        retention = Retention.at_expiry("expires_at", grace=KEEP_EXPIRED)
        constraints = [
            # A tenant is a kind AND an id or neither (TenantColumns).
            Check(
                "hyper_onetime_links_tenant_pair",
                Q(tenant_kind__isnull=True, tenant_id__isnull=True)
                | Q(tenant_kind__isnull=False, tenant_id__isnull=False),
            ),
        ]

    id: int = Field(primary_key=True, auto=True)
    reference_hash: str = Field(min_length=64, max_length=64, unique=True, exclude=True)
    purpose: str = Field(min_length=1, max_length=PURPOSE_MAX)
    action: str = Field(min_length=1, max_length=ACTION_MAX)
    subject_type: str = Field(min_length=1, max_length=SUBJECT_TYPE_MAX)
    subject_id: int = Field(big=True)
    user_id: int = Field(foreign_key=User, on_delete="CASCADE", index=True)
    expires_at: datetime = Field()
    consumed_at: datetime | None = Field(default=None)
    tenant_kind: TenantKind | None = Field(default=None)
    """WHAT the id of the tenant the link was minted in names; NULL for a
    link minted in no tenant, exactly when tenant_id is."""
    tenant_id: int | None = Field(default=None, db_type="BIGINT")
    """The tenant the link was minted in, in the id space tenant_kind names."""
    tenant_hierarchy: list[int] = Field(
        default_factory=list,
        db_type="BIGINT[]",
        db_default=DatabaseDefault("'{}'"),
    )
    """That tenant's ancestor chain (TenantRef.hierarchy); empty when none."""
    tenant_slug: str = Field(default="")
    """The name the minting request reached the tenant by; a label only."""


@dataclass(frozen=True, slots=True)
class LinkPurpose:
    """What links of one purpose may do, and for how long."""

    name: str
    actions: frozenset[str]
    ttl: timedelta = timedelta(hours=24)

    def __post_init__(self) -> None:
        if not 1 <= len(self.name) <= PURPOSE_MAX:
            raise ValueError(f"a link purpose is 1 to {PURPOSE_MAX} characters")
        if not self.actions or any(not 1 <= len(a) <= ACTION_MAX for a in self.actions):
            raise ValueError(
                f"a purpose names 1+ actions of 1 to {ACTION_MAX} characters"
            )
        if self.ttl <= timedelta(0):
            raise ValueError("a link lives a positive time")


@dataclass(frozen=True, slots=True)
class _Registered:
    purpose: LinkPurpose
    #: Built at the purpose's first link, so registering it at import needs
    #: no secret.
    signer: TokenEngineSpec


_PURPOSES: Registry[str, _Registered] = Registry(
    subject="link purpose", call="register_link_purpose"
)


def register_link_purpose(purpose: LinkPurpose) -> LinkPurpose:
    """Declare ``purpose`` (at import): its engine is derived at its first
    link, once (an import needs no secret)."""
    existing = _PURPOSES.get(purpose.name)
    if existing is not None and existing.purpose == purpose:
        return purpose
    _PURPOSES.register(
        purpose.name,
        _Registered(
            purpose,
            TokenEngineSpec.derived(SESSION_SECRETS, f"onetime:{purpose.name}"),
        ),
    )
    return purpose


class LinkRefusal(Enum):
    FORGED = "forged"
    """The token is not one this deployment signed for the purpose."""
    UNKNOWN = "unknown"
    EXPIRED = "expired"
    USED = "used"


class LinkRefused(ValueError):
    """A link that does nothing, and why."""

    def __init__(self, reason: LinkRefusal) -> None:
        super().__init__(f"this link is {reason.value}")
        self.reason = reason


@dataclass(frozen=True, slots=True)
class Link:
    """A link as its holder may act on it."""

    id: int
    purpose: str
    action: str
    subject: EntityRef
    user_id: int
    expires_at: datetime
    tenant: TenantRef | None
    """The tenant the link was minted in (None: none) — its kind, id,
    hierarchy and slug — which the handler acts inside."""


def _registered(name: str) -> _Registered:
    found = _PURPOSES.get(name)
    if found is None:
        raise LookupError(f"no link purpose {name!r} is registered")
    return found


def _link(row: OneTimeLink) -> Link:
    return Link(
        id=row.id,
        purpose=row.purpose,
        action=row.action,
        subject=EntityRef(row.subject_type, row.subject_id),
        user_id=row.user_id,
        expires_at=row.expires_at,
        tenant=TenantColumns.stored(
            None if row.tenant_kind is None else row.tenant_kind.value,
            row.tenant_id,
            row.tenant_hierarchy,
            row.tenant_slug,
        ).ref(),
    )


async def mint(
    purpose: str,
    subject: EntityRef,
    *,
    user_id: int,
    action: str,
    at: datetime | None = None,
    db: Database,
) -> str:
    """A link for ``user_id`` to do ``action`` to ``subject``, live for the
    purpose's ttl from ``at``; the token for its URL (written on ``db``,
    inside the caller's transaction when one is open)."""
    registered = _registered(purpose)
    if action not in registered.purpose.actions:
        raise ValueError(f"{purpose!r} links do not {action!r}")
    now = at if at is not None else utc_now()
    reference = token_urlsafe(32)
    tenant = TenantColumns.of(get_tenant())
    await (
        authority_objects(OneTimeLink, _THIS)
        .using(db)
        .bulk_create(
            [
                OneTimeLink(
                    reference_hash=sha256_hex(reference.encode("utf-8")),
                    purpose=purpose,
                    action=action,
                    subject_type=subject.type,
                    subject_id=subject.int_id,
                    user_id=user_id,
                    expires_at=now + registered.purpose.ttl,
                    tenant_kind=tenant.kind,
                    tenant_id=tenant.tenant_id,
                    tenant_hierarchy=list(tenant.hierarchy),
                    tenant_slug=tenant.slug,
                )
            ]
        )
    )
    return registered.signer.engine().encode_ref(reference)


def _reference_hash(purpose: str, token: str) -> str:
    """The stored hash a token names, or FORGED before any read."""
    if not token or len(token) > TOKEN_MAX:
        raise LinkRefused(LinkRefusal.FORGED)
    reference = _registered(purpose).signer.engine().decode_ref(token)
    if reference is None:
        raise LinkRefused(LinkRefusal.FORGED)
    return sha256_hex(reference.encode("utf-8"))


async def _row(purpose: str, reference_hash: str, db: Database) -> OneTimeLink:
    row = (
        await OneTimeLink.objects.using(db)
        .filter(reference_hash=reference_hash, purpose=purpose)
        .first()
    )
    if row is None:
        raise LinkRefused(LinkRefusal.UNKNOWN)
    return row


async def peek(
    purpose: str, token: str, *, at: datetime | None = None, db: Database
) -> Link:
    """The live link ``token`` names, not spent (refused as :func:`consume`
    would refuse it)."""
    row = await _row(purpose, _reference_hash(purpose, token), db)
    now = at if at is not None else utc_now()
    if row.consumed_at is not None:
        raise LinkRefused(LinkRefusal.USED)
    if row.expires_at <= now:
        raise LinkRefused(LinkRefusal.EXPIRED)
    return _link(row)


async def consume(
    purpose: str, token: str, *, at: datetime | None = None, db: Database
) -> Link:
    """Spend the link ``token`` names: exactly one caller ever gets it."""
    reference_hash = _reference_hash(purpose, token)
    now = at if at is not None else utc_now()
    spent = await (
        authority_objects(OneTimeLink, _THIS)
        .using(db)
        .filter(
            reference_hash=reference_hash,
            purpose=purpose,
            consumed_at__isnull=True,
            expires_at__gt=now,
        )
        .update(consumed_at=now, returning=["id"])
    )
    row = await _row(purpose, reference_hash, db)
    if not spent:
        if row.consumed_at is not None:
            raise LinkRefused(LinkRefusal.USED)
        raise LinkRefused(LinkRefusal.EXPIRED)
    return _link(row)


for _cls in (LinkPurpose, Link, _Registered):
    pin_class(_cls)
del _cls
