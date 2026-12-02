"""Resource keys: an organization-owned credential for ONE thing it owns.

An organization API key (:mod:`hyperdjango.orgs.api_keys`) acts as its
creator, or as a role, over the whole organization, and travels as
``Authorization: Bearer`` / ``X-API-Key``. Some machine callers need less and
send it elsewhere: a monitoring system posting events for one pager service
puts its routing key in the JSON body (PagerDuty Events v2), or in the
password of HTTP Basic (Alertmanager), or in a header of its own. A resource
key is that credential:

* a row of a concrete model built on :class:`TenantSignedKeyMixin` — the
  organization's (``TenantMixin``), naming the resource in the model's own
  columns (``service_id``), signed with keys derived for its table, shown once,
  rotatable with an overlap, revocable, bounded per organization;
* verified by :class:`ResourceKeyAuth` from a DECLARED transport
  (:class:`KeyTransport`) on declared paths only, never the headers the
  organization key owns;
* established as an :class:`~hyperdjango.orgs.principal.OrgPrincipal` with
  ``via=SERVICE``, the key's scopes and no roles — so the organization
  resolver, the usage meter, the plan's rate tier and the organization guards
  treat the request as the organization's, exactly as they treat an
  organization key's, with no code in the service.

A handler reached by one requires it (:func:`resource_key`) and reads which
key (:func:`request_resource_key_id`) — the service never reads
``request.api_principal``.

The declared paths take no ambient authority: :func:`resource_key` refuses a
request that did not present a key of the model (401), whatever cookie it
carried, so a cross-site form post with a session cookie and no key acts as
nobody. That is what makes it sound to exempt those paths from the CSRF
double-submit (``use_web_stack(csrf_exempt_prefixes=transport.prefixes)``):
the token protects ambient credentials, and these paths accept none.
"""

import base64
import binascii
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, ClassVar

from hyperdjango.auth.key_auth import (
    INVALID_KEY_DETAIL,
    Admission,
    SignedKeyAuth,
    notify_revocation,
    own_int,
    own_names,
    own_str,
    touch_anchor,
    touch_last_used,
)
from hyperdjango.auth.user import PrincipalVia, User
from hyperdjango.clock import utc_now
from hyperdjango.conf import get_setting
from hyperdjango.exceptions import HTTPException, register_exception_status
from hyperdjango.expressions import F, Q
from hyperdjango.guard.types import (
    DenyReason,
    GuardContext,
    GuardDenial,
    GuardRequirement,
    RequirementKind,
)
from hyperdjango.identity import check_scope_name, parse_scopes
from hyperdjango.immortal import immortal, object_setattr, pin_class
from hyperdjango.models import Field
from hyperdjango.native import fast_json_loads
from hyperdjango.orgs.context import org_context, require_org_id
from hyperdjango.orgs.lifecycle import in_service
from hyperdjango.orgs.models import ORG_BLOB_COLUMNS, Organization
from hyperdjango.orgs.principal import OrgPrincipal
from hyperdjango.signing import APIKeyResult, SignedAPIKeyMixin, api_key_signing_keys
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.tenancy import TenantKind, TenantMixin

#: The longest a rotated-out key keeps working beside its successor.
MAX_ROTATION_OVERLAP = timedelta(days=30)

#: The longest name a resource key carries.
RESOURCE_KEY_NAME_MAX = 100

#: Headers a declared transport may not read: the organization key's own.
#: ``OrgAPIKeyAuth`` refuses every bearer token and ``X-API-Key`` it did not
#: mint, so a resource key there would be refused before it was read.
_ORG_KEY_HEADERS = frozenset({"authorization", "x-api-key"})

_resource_key_auth_total = _tel_metrics.CounterVec(
    "hyperdjango_resource_key_auth_total",
    "Resource-key authentication outcomes by result. 'forged' counts keys "
    "rejected by signature before any query",
    label_names=("result",),
)


class ResourceKeyLimit(ValueError):
    """The organization already holds as many active keys of this kind as
    the model allows (409)."""


register_exception_status(ResourceKeyLimit, 409, safe_detail=True)


@dataclass(frozen=True, slots=True)
class RotatedResourceKey:
    """A rotation's outcome: the key's id, its new raw key (shown once), and
    until when the previous one keeps working (None: it stopped at once)."""

    key_id: int
    raw_key: str
    previous_valid_until: datetime | None


class TenantSignedKeyMixin(SignedAPIKeyMixin, TenantMixin):
    """A signed key one organization owns, for one resource it names.

    A concrete model declares ``Meta.table``, the resource's foreign key, and
    a ``TokenConfig`` naming only ``key_display_prefix`` (which must not be
    the organization key's); its signing keys are derived here for its table
    from the deployment's API-key secrets — declaring ``keys`` is refused, as
    for a service identity.

    ``previous_key_hash`` / ``previous_key_expires_at`` hold the key a
    rotation replaced, which keeps authenticating until its deadline (one
    rotation slot). ``max_active_per_tenant`` bounds how many active keys of
    the kind an organization may hold.
    """

    tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION
    max_active_per_tenant: ClassVar[int] = 200

    class Meta:
        abstract = True

    name: str = Field(default="", max_length=RESOURCE_KEY_NAME_MAX)
    created_by_user_id: int | None = Field(
        default=None, foreign_key=User, on_delete="SET NULL"
    )
    last_used_at: datetime | None = Field(default=None)
    previous_key_hash: str | None = Field(default=None, unique=True, exclude=True)
    previous_key_expires_at: datetime | None = Field(default=None)

    def __init_subclass__(cls, **kwargs) -> None:
        config = cls.__dict__.get("TokenConfig")
        if config is not None:
            if "keys" in config.__dict__:
                raise TypeError(
                    f"{cls.__name__}.TokenConfig.keys: a resource key's signing "
                    "keys are the deployment's API-key secrets for its table; "
                    "declare only key_display_prefix"
                )
            prefix = config.__dict__.get("key_display_prefix", "")
            if not prefix or prefix == get_setting("ORG_API_KEY_PREFIX"):
                raise TypeError(
                    f"{cls.__name__}.TokenConfig.key_display_prefix: a resource "
                    "key names its own prefix, never the organization key's"
                )
            meta = cls.__dict__.get("Meta")
            table = meta.__dict__.get("table") if meta is not None else None
            if not table:
                raise TypeError(
                    f"{cls.__name__}: a resource key declares Meta.table, which "
                    "its signing keys are bound to"
                )
            config.keys = api_key_signing_keys(table)
        super().__init_subclass__(**kwargs)

    @classmethod
    async def verify_reference_hash(cls, reference_hash: str, db=None):
        """The active key whose current hash, or whose previous one still
        inside its rotation overlap, is ``reference_hash`` — read across
        organizations, since the key is what names the organization; None
        when there is none or it has expired."""
        now = utc_now()
        qs = cls.objects.unscoped() if db is None else cls.objects.using(db).unscoped()
        key = await qs.filter(
            Q(key_hash=reference_hash)
            | Q(previous_key_hash=reference_hash, previous_key_expires_at__gt=now),
            is_active=True,
        ).first()
        if key is None or (key.expires_at is not None and now > key.expires_at):
            return None
        return key

    @classmethod
    async def mint(
        cls,
        *,
        by: int | None,
        scopes: str,
        name: str = "",
        expires_at: datetime | None = None,
        db,
        **resource: Any,  # noqa: ANN401 — the concrete model's own columns
    ) -> APIKeyResult:
        """A new key of the acting organization for the resource ``resource``
        names (the concrete model's columns, ``service_id=…``); its raw key is
        on the result and nowhere else.

        Raises:
            ResourceKeyLimit: the organization holds ``max_active_per_tenant``
                active, unexpired keys of this kind already.
            ValueError: an empty scope list, a scope not written to the
                platform's rule (``<area>.<verb>``), or a name past its bound.
        """
        org_id = require_org_id()
        requested = parse_scopes(scopes)
        if not requested:
            raise ValueError("a resource key names at least one scope")
        for scope in requested:
            check_scope_name(scope)
        if len(name) > RESOURCE_KEY_NAME_MAX:
            raise ValueError(
                f"a resource key name is at most {RESOURCE_KEY_NAME_MAX} characters"
            )
        # A key that can still authenticate: an expired one cannot, so it
        # does not hold a place against the bound.
        held = await (
            cls.objects.using(db)
            .filter(Q(expires_at=None) | Q(expires_at__gt=utc_now()), is_active=True)
            .count()
        )
        if held >= cls.max_active_per_tenant:
            raise ResourceKeyLimit(
                f"organization {org_id} holds {held} active keys of this kind "
                f"(at most {cls.max_active_per_tenant})"
            )
        return await cls.generate(
            db=db,
            created_by_user_id=by,
            scopes=scopes,
            name=name,
            expires_at=expires_at,
            **resource,
        )

    @classmethod
    async def rotate(
        cls, key_id: int, *, overlap: timedelta, db
    ) -> RotatedResourceKey | None:
        """Give the acting organization's active key ``key_id`` a new raw key.

        The replaced one keeps authenticating for ``overlap`` (zero ends it at
        once); one an earlier rotation left in its overlap ends now. One
        UPDATE — PostgreSQL evaluates every SET against the row as it was.
        None when the organization holds no such active key.
        """
        require_org_id()
        if overlap < timedelta(0) or overlap > MAX_ROTATION_OVERLAP:
            raise ValueError(
                f"rotation overlap {overlap!r} is outside 0..{MAX_ROTATION_OVERLAP!r}"
            )
        material = cls.new_key_material()
        until = utc_now() + overlap if overlap > timedelta(0) else None
        rows = await (
            cls.objects.using(db)
            .filter(id=key_id, is_active=True)
            .update(
                previous_key_hash=F("key_hash") if until is not None else None,
                previous_key_expires_at=until,
                key_hash=material.reference_hash,
                key_prefix=material.key_prefix,
                returning=["id", "previous_key_hash"],
            )
        )
        if not rows:
            return None
        # The replaced hash's cached verification carried no deadline; drop
        # it — once the write commits, so a request racing the rotation
        # cannot cache the row as it was — and the overlap is read again with
        # its new one.
        _drop_cached_when_committed(db, org_id=require_org_id())
        return RotatedResourceKey(
            key_id=rows[0]["id"],
            raw_key=material.raw_key,
            previous_valid_until=until,
        )

    @classmethod
    async def revoke(cls, key_id: int, *, db) -> bool:
        """Deactivate the acting organization's key ``key_id``: neither its
        current nor its previous raw key authenticates again (every cached
        verification in this process is dropped when this returns). False
        when the organization has no such key."""
        org_id = require_org_id()
        rows = await (
            cls.objects.using(db)
            .filter(id=key_id)
            .update(is_active=False, returning=["id"])
        )
        if not rows:
            return False
        _drop_cached_when_committed(db, org_id=org_id)
        return True


def _drop_cached_when_committed(db, *, org_id: int) -> None:
    """Drop every live :class:`ResourceKeyAuth`'s cached verifications of the
    organization's keys once ``db``'s transaction commits (at once outside
    one)."""
    db.on_commit(lambda: notify_revocation(ResourceKeyAuth, org_id=org_id))


@dataclass(frozen=True, slots=True)
class KeyTransport:
    """Where a resource key travels, and on which paths it is read.

    ``prefixes`` are path prefixes, segment-anchored (``/v2`` reads ``/v2``
    and ``/v2/enqueue``, never ``/v2x``); nothing outside them is read, so a
    route elsewhere never sees a resource key. Then, first found wins:
    ``header`` (read verbatim; never ``Authorization`` or ``X-API-Key``,
    which the organization key owns), ``bearer`` (``Authorization: Bearer``
    — on these paths a bearer token is the resource key's, and the
    organization key layer leaves a request this one admitted alone; an
    organization key presented as a bearer here is refused as a forged
    resource key), ``basic`` (the password of HTTP Basic), ``json_field`` (a
    top-level string of a JSON body).
    """

    prefixes: tuple[str, ...]
    header: str = ""
    bearer: bool = False
    basic: bool = False
    json_field: str = ""

    def __post_init__(self) -> None:
        if not self.prefixes or any(
            not p.startswith("/") or (p != "/" and p.endswith("/"))
            for p in self.prefixes
        ):
            raise ValueError(
                "KeyTransport.prefixes: one or more paths, each starting with "
                f"'/' and not ending with one, got {self.prefixes!r}"
            )
        if not (self.header or self.bearer or self.basic or self.json_field):
            raise ValueError(
                "KeyTransport names a header, bearer, basic or a json_field"
            )
        if self.header.lower() in _ORG_KEY_HEADERS:
            raise ValueError(
                f"KeyTransport.header {self.header!r} is the organization key's; "
                "a resource key travels in a header of its own"
            )
        object_setattr(self, "header", immortal(self.header.lower()))

    def covers(self, path: str) -> bool:
        """Whether a request to ``path`` is read for a resource key."""
        return any(
            path == prefix or path.startswith(prefix + "/") or prefix == "/"
            for prefix in self.prefixes
        )


def _basic_password(header: str) -> str | None:
    scheme, _, encoded = header.partition(" ")
    if scheme.lower() != "basic" or not encoded:
        return None
    try:
        decoded = base64.b64decode(encoded.strip(), validate=True).decode("utf-8")
    except binascii.Error, UnicodeDecodeError:
        return None
    _user, sep, password = decoded.partition(":")
    return password if sep and password else None


@dataclass(slots=True, eq=False)
class _ResourceFacts:
    """What a verified resource key authorizes, held for the cache TTL."""

    key_id: int
    org_id: int
    scopes: frozenset[str]
    expires_at: datetime | None
    org_is_active: bool
    org_slug: str
    org_name: str
    last_touch: float


@dataclass
class ResourceKeyAuth(SignedKeyAuth[_ResourceFacts, int, None]):
    """Middleware that turns a resource key into the organization's principal.

    The verification maps, the per-thread front, the revocation fan-out and
    the ``last_used_at`` throttle are :class:`SignedKeyAuth`'s; this answers
    where the key is read (:attr:`transport`), that it is read across
    organizations (the key names one), and that what it establishes is the
    organization's: ``OrgPrincipal(via=SERVICE, scopes=…, key_table=…)``. A key
    whose organization is out of service is answered 403.

    Install it through ``use_web_stack(identities=(...))`` so it runs before
    the organization layer's tenant resolver.
    """

    outcomes: ClassVar[_tel_metrics.CounterVec] = _resource_key_auth_total

    model: type[TenantSignedKeyMixin]
    # Defaulted only because the base's fields before it are; a middleware
    # built without one is refused at construction.
    transport: KeyTransport | None = None
    _table: str = field(init=False, repr=False, default="")

    def __post_init__(self) -> None:
        if self.transport is None:
            raise TypeError("ResourceKeyAuth(model=..., transport=KeyTransport(...))")
        self._table = immortal(self.model._meta.table)
        super().__post_init__()

    def _cache_ttl_setting_name(self) -> str:
        return "ORG_API_KEY_CACHE_TTL_SECONDS"

    def _configured_cache_ttl(self) -> float:
        # Spelled out for the gate that proves every declared setting has a
        # reader: an organization-owned credential, one lifetime.
        return float(get_setting("ORG_API_KEY_CACHE_TTL_SECONDS"))

    def _raw_key(self, request) -> str | None:
        transport = self.transport
        assert transport is not None  # refused at construction
        if not transport.covers(request.path):
            return None
        headers = request.headers
        if transport.header:
            value = headers.get(transport.header)
            if value:
                return value.strip() or None
        if transport.bearer:
            value = headers.get("authorization")
            if value:
                scheme, _, token = value.partition(" ")
                if scheme.lower() == "bearer" and token.strip():
                    return token.strip()
        if transport.basic:
            value = headers.get("authorization")
            if value:
                password = _basic_password(value)
                if password is not None:
                    return password
        if transport.json_field and request.body and request.is_json:
            try:
                document = fast_json_loads(request.body)
            except ValueError:
                # The handler's body reader answers an unparsable body; with
                # no key read here it meets the guard's 401 first.
                return None
            if isinstance(document, dict):
                value = document.get(transport.json_field)
                if isinstance(value, str) and value:
                    return value
        return None

    async def _verify(self, reference_hash: str, request) -> _ResourceFacts:
        qs = self.model.objects.unscoped()
        if self.db is not None:
            qs = self.model.objects.using(self.db).unscoped()
        now = utc_now()
        key = await qs.filter(
            Q(key_hash=reference_hash)
            | Q(previous_key_hash=reference_hash, previous_key_expires_at__gt=now)
        ).first()
        if key is None:
            await self._refuse(request, "unknown", 401, INVALID_KEY_DETAIL)
        if not key.is_active:
            await self._refuse(request, "revoked", 401, INVALID_KEY_DETAIL)
        expires_at = key.expires_at
        if key.key_hash != reference_hash:
            # The previous key, inside its rotation overlap: it stops at the
            # overlap's end even while this verification is cached.
            overlap_end = key.previous_key_expires_at
            if overlap_end is not None and (
                expires_at is None or overlap_end < expires_at
            ):
                expires_at = overlap_end
        if expires_at is not None and now > expires_at:
            await self._refuse(request, "expired", 401, INVALID_KEY_DETAIL)
        org_qs = Organization.objects
        if self.db is not None:
            org_qs = org_qs.using(self.db)
        org = await org_qs.defer(*ORG_BLOB_COLUMNS).filter(id=key.tenant_id).first()
        if org is not None and not await in_service(self.db, org.id):
            org = None
        last_touch = float("-inf")
        if self.touch and org is not None:
            with org_context(key.tenant_id):
                await touch_last_used(self.model, key, db=self.db)
            last_touch = touch_anchor(key.last_used_at, self.clock())
        return _ResourceFacts(
            key_id=key.id,
            org_id=key.tenant_id,
            scopes=parse_scopes(key.scopes),
            expires_at=expires_at,
            org_is_active=org is not None,
            org_slug=org.slug if org is not None else "",
            org_name=org.name if org is not None else "",
            last_touch=last_touch,
        )

    async def _check_entry(self, entry: _ResourceFacts, request) -> None:
        if not entry.org_is_active:
            await self._refuse(
                request,
                "org_inactive",
                403,
                "Organization inactive",
                context=f" org={entry.org_id}",
            )

    async def _touch(self, entry: _ResourceFacts, now: float) -> None:
        # The key row is the organization's: written inside its context.
        with org_context(entry.org_id):
            await super()._touch(entry, now)

    async def _admit(self, entry: _ResourceFacts, request, expiry: float) -> Admission:
        principal = OrgPrincipal(
            org_id=own_int(entry.org_id),
            user_id=None,
            scopes=own_names(entry.scopes),
            via=PrincipalVia.SERVICE,
            org_slug=own_str(entry.org_slug),
            org_name=own_str(entry.org_name),
            key_id=own_int(entry.key_id),
            key_table=self._table,
        )
        return Admission(principal=principal, api_principal=principal, expiry=expiry)


@dataclass(frozen=True, slots=True)
class _ResourceKeyCheck:
    """``resource_key(Model)``, compiled."""

    table: str

    async def evaluate(self, request: Any, ctx: GuardContext) -> GuardDenial | None:  # noqa: ANN401 — the guard's request
        principal = request.api_principal
        if principal is not None and principal.key_table == self.table:
            return None
        return GuardDenial(
            DenyReason.NOT_AUTHENTICATED,
            "A key for this resource is required",
        )


def resource_key(model: type[TenantSignedKeyMixin]) -> GuardRequirement:
    """Require the request to have presented an active key of ``model``.

    Nothing else passes — not a session (whatever cookie the request carried),
    not an organization key: the route acts only for a caller holding a key
    of this kind, so it takes no ambient authority (module docstring). 401.
    """
    check = immortal(_ResourceKeyCheck(table=immortal(model._meta.table)))
    return immortal(
        GuardRequirement(
            kind=RequirementKind.PRECONDITION,
            name=immortal(f"resource_key:{model._meta.table}"),
            evaluate_fn=immortal(check.evaluate),
        )
    )


def presented_resource_key_id(request, model: type[TenantSignedKeyMixin]) -> int | None:
    """The id of the ``model`` key the request authenticated with, or None.

    For code that runs whether or not a guard admitted the request — a
    middleware recording what a route answered reads it after the handler, and
    a body refused before any guard ran authenticated no key.
    """
    principal = request.api_principal
    if principal is None or principal.key_table != model._meta.table:
        return None
    return principal.key_id


def request_resource_key_id(request, model: type[TenantSignedKeyMixin]) -> int:
    """The id of the ``model`` key the request presented.

    Raises:
        HTTPException: 401 when it presented none (a route reads this behind
            :func:`resource_key`, so this is the guard's answer again).
    """
    key_id = presented_resource_key_id(request, model)
    if key_id is None:
        raise HTTPException(401, "A key for this resource is required")
    return key_id


for _cls in (
    RotatedResourceKey,
    KeyTransport,
    _ResourceFacts,
    _ResourceKeyCheck,
    ResourceKeyAuth,
):
    pin_class(_cls)
del _cls

__all__ = [
    "MAX_ROTATION_OVERLAP",
    "RESOURCE_KEY_NAME_MAX",
    "KeyTransport",
    "ResourceKeyAuth",
    "ResourceKeyLimit",
    "RotatedResourceKey",
    "TenantSignedKeyMixin",
    "presented_resource_key_id",
    "request_resource_key_id",
    "resource_key",
]
